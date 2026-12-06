"""test_unscanned_published_gate — tests for
`dispatch_end_of_run_unscanned_published_check`, the third end-of-run leg
(task: close Group A of state/audits/2026-08-05-first-full-payload-identity-
findings.md and the structural gap underneath it -- "the set of files
published equals the set of files the transform sweep actually visited"
has never been asserted anywhere; the publish allowlist and the transform
surface are two independently-maintained tables and nothing compares them).

Drives the REAL `coordinator_core.percolate.surface.iter_surface_files` (no
fake/stub for it -- the whole point of this leg is catching real
`file_surface` gaps, so faking the surface walk would defeat the test).

ADMISSION-INVERTED 2026-08-05 (surface.py module docstring, team-lead ruling): a
published file no longer needs a matching extension or shebang to be in-surface --
admission is default-open, narrowed only by exclusion (symlink/exclude_prefixes/
exclude_basenames/exclude_globs) or content-detected binary. `include_extensions`/
`shebang_prefixes` remain available as OPT-IN narrowing via a row's
`narrow_to_include_extensions: true` (no real store row sets this key today).

Covers:
  * the exact Group A shape (extensionless, no `#!` first line) is now admitted
    by default and passes, not flagged
    (`test_extensionless_no_shebang_file_is_admitted_by_default_and_passes`);
  * a row that opts INTO narrowing still gets the pre-inversion, extension-gated
    behavior (`test_narrowed_row_extensionless_no_shebang_file_still_fails`);
  * content-detected binary is unscanned and fails even under the new default
    (`test_binary_content_is_unscanned_and_fails_even_by_default`);
  * a published file excluded by `exclude_globs` is a hard failure with
    that reason named (`test_exclude_glob_excluded_file_fails_with_reason`);
  * a clean tree (every published file is in-surface by default) passes
    (`test_every_published_file_scanned_passes`);
  * `.git/*` internals are excluded structurally, never flagged
    (`test_git_internals_are_structurally_excluded_not_flagged`);
  * a file whose relative path is in the exceptions list is visible (a
    NOTE, not silence) but does not fail
    (`test_ratified_exception_is_visible_but_not_a_failure`);
  * a malformed exceptions entry (missing `reason`) is a fail-closed load
    error, not a silent skip (`test_malformed_exception_entry_fails_closed`);
  * `--target` filtering does NOT make this leg advisory, unlike the other
    two end-of-run legs (`test_target_filtered_run_still_hard_fails`).

Run: python -m pytest coordinator/bin/tests/test_unscanned_published_gate.py -q
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location(
        "publish_unscanned_published_gate_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _target(tmp_path: Path, name="t") -> "publish.ResolvedTarget":
    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / ".git").mkdir()
    return publish.ResolvedTarget(name=name, mode="mirror", source_dir=src, dest_dir=dst)


class TestUnscannedPublishedCheckDirect:
    def test_extensionless_no_shebang_file_is_admitted_by_default_and_passes(self, tmp_path):
        """ADMISSION-INVERTED 2026-08-05: this is the exact Group A shape
        (state/audits/2026-08-05-first-full-payload-identity-findings.md) --
        an extensionless file with a plain comment, not a `#!` first line.
        `include_extensions` no longer gates admission, so this is now
        in-surface by default and the check must NOT flag it. Was the
        pre-inversion `test_extensionless_no_shebang_file_is_unscanned_and_fails`;
        renamed to assert the fixed behavior rather than the closed bug."""
        target = _target(tmp_path)
        (target.dest_dir / "some-cli-trampoline").write_text(
            "# a comment, not a shebang\nprint('raw agent-klabauter')\n", encoding="utf-8"
        )
        section = {"file_surface": {"include_extensions": ["*.py"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True

    def test_narrowed_row_extensionless_no_shebang_file_still_fails(self, tmp_path, capsys):
        target = _target(tmp_path)
        (target.dest_dir / "some-cli-trampoline").write_text(
            "# a comment, not a shebang\nprint('raw agent-klabauter')\n", encoding="utf-8"
        )
        section = {
            "file_surface": {
                "include_extensions": ["*.py"],
                "narrow_to_include_extensions": True,
            }
        }

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "some-cli-trampoline" in captured.err
        assert "unscanned-published check FAILED" in captured.err
        assert "narrow_to_include_extensions is set" in captured.err

    def test_binary_content_is_unscanned_and_fails_even_by_default(self, tmp_path, capsys):
        target = _target(tmp_path)
        (target.dest_dir / "asset.bin").write_bytes(b"\x00\x01binary")
        section = {"file_surface": {}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "asset.bin" in captured.err
        assert "content-detected binary" in captured.err

    def test_exclude_glob_excluded_file_fails_with_reason(self, tmp_path, capsys):
        target = _target(tmp_path)
        (target.dest_dir / "depersonalize-identity.example.yaml").write_text(
            "# agent-klabauter\n", encoding="utf-8"
        )
        section = {
            "file_surface": {
                "include_extensions": ["*.yaml"],
                "exclude_globs": ["*depersonalize*"],
            }
        }

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "depersonalize-identity.example.yaml" in captured.err
        assert "exclude_basenames/exclude_globs" in captured.err

    def test_git_internals_are_structurally_excluded_not_flagged(self, tmp_path):
        """`.git/*` is destination-repo plumbing no row's sync ever touches
        -- excluded at the mechanism level (_STRUCTURAL_NEVER_PUBLISHED_PREFIX),
        not something that should ever need a ratified exception entry.
        First found live on this leg's real-payload run (~20 `.git/*`
        false positives) before this exclusion existed."""
        target = _target(tmp_path)
        (target.dest_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (target.dest_dir / ".git" / "hooks").mkdir()
        (target.dest_dir / ".git" / "hooks" / "pre-commit.sample").write_text(
            "#!/bin/sh\n", encoding="utf-8"
        )
        section = {"file_surface": {"include_extensions": ["*.py"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True

    def test_pycache_pyc_is_structurally_excluded_not_flagged(self, tmp_path):
        target = _target(tmp_path)
        pycache = target.dest_dir / "coordinator_core" / "__pycache__"
        pycache.mkdir(parents=True)
        (pycache / "__init__.cpython-313.pyc").write_bytes(b"\x00fake bytecode")
        (target.dest_dir / "stray.pyo").write_bytes(b"\x00also bytecode")
        section = {"file_surface": {"include_extensions": ["*.py"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True

    def test_unscanned_source_file_still_fails_alongside_pycache_noise(self, tmp_path, capsys):
        target = _target(tmp_path)
        pycache = target.dest_dir / "coordinator_core" / "__pycache__"
        pycache.mkdir(parents=True)
        (pycache / "__init__.cpython-313.pyc").write_bytes(b"\x00fake bytecode")
        section = {"file_surface": {}}
        (target.dest_dir / "unscanned_leak.py").write_text(
            "print('this should have been scanned')\n", encoding="utf-8"
        )

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)],
            target_filtered=False,
            visited_files_by_repo_root={publish._dest_repo_root(target.dest_dir) or target.dest_dir: set()},
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "unscanned_leak.py" in captured.err
        assert "unscanned-published check FAILED" in captured.err
        assert "__pycache__" not in captured.err
        assert ".pyc" not in captured.err

    def test_fleet_env_is_structurally_excluded_not_flagged(self, tmp_path):
        """`.fleet-env/*` is a dest-local virtualenv -- untracked, gitignored at
        dest, absent from every row's source tree, zero bytes written to it by
        any round -- the SAME structural class as `.git/*` (§ surface.
        STRUCTURAL_NEVER_PUBLISHED_PREFIXES). Excluded at the mechanism level
        (`_is_structurally_never_published`), never a per-file ratified
        exception. First observed live: a real
        agent-klabauter-publish-repo-toplevel run's 26,405-file `.fleet-env`
        landed entirely in the `published` set with nothing ever scanning it."""
        target = _target(tmp_path)
        venv = target.dest_dir / ".fleet-env" / "lib" / "python3.14" / "site-packages" / "scipy"
        venv.mkdir(parents=True)
        (venv / "extension.py").write_text("def f(): pass\n", encoding="utf-8")
        section = {"file_surface": {"include_extensions": ["*.py"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True

    def test_unscanned_source_file_still_fails_alongside_fleet_env_noise(self, tmp_path, capsys):
        target = _target(tmp_path)
        venv = target.dest_dir / ".fleet-env" / "lib" / "python3.14" / "site-packages"
        venv.mkdir(parents=True)
        (venv / "extension.py").write_text("def f(): pass\n", encoding="utf-8")
        section = {"file_surface": {}}
        (target.dest_dir / "unscanned_leak.py").write_text(
            "print('this should have been scanned')\n", encoding="utf-8"
        )

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)],
            target_filtered=False,
            visited_files_by_repo_root={publish._dest_repo_root(target.dest_dir) or target.dest_dir: set()},
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "unscanned_leak.py" in captured.err
        assert "unscanned-published check FAILED" in captured.err
        assert ".fleet-env" not in captured.err

    def test_fleet_env_prior_is_structurally_excluded_not_flagged(self, tmp_path):
        """`.fleet-env.prior/*` is the rollback copy left by a fleet-env migration in
        flight -- a SIBLING directory to `.fleet-env`, not a sub-path of it, so
        segment-exact matching (§ surface.STRUCTURAL_NEVER_PUBLISHED_PREFIXES) needs
        its own individual name to cover it. Same dest-local, never-source class as
        `.fleet-env` itself. Observed live: a real
        agent-klabauter-publish-repo-toplevel run reported
        `.fleet-env.prior/Lib/site-packages/psutil/_psutil_windows.pyd` (and
        `rpds`/`_yaml`/`python.exe`) as unscanned-published, dying the run's
        end-of-run gate."""
        target = _target(tmp_path)
        venv = target.dest_dir / ".fleet-env.prior" / "Lib" / "site-packages" / "psutil"
        venv.mkdir(parents=True)
        (venv / "_psutil_windows.pyd").write_bytes(b"\x00fake pyd bytes")
        section = {"file_surface": {"include_extensions": ["*.py"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True

    def test_unscanned_source_file_still_fails_alongside_fleet_env_prior_noise(self, tmp_path, capsys):
        target = _target(tmp_path)
        venv = target.dest_dir / ".fleet-env.prior" / "Lib" / "site-packages"
        venv.mkdir(parents=True)
        (venv / "psutil.pyd").write_bytes(b"\x00fake pyd bytes")
        section = {"file_surface": {}}
        (target.dest_dir / "unscanned_leak.py").write_text(
            "print('this should have been scanned')\n", encoding="utf-8"
        )

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)],
            target_filtered=False,
            visited_files_by_repo_root={publish._dest_repo_root(target.dest_dir) or target.dest_dir: set()},
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "unscanned_leak.py" in captured.err
        assert "unscanned-published check FAILED" in captured.err
        assert ".fleet-env.prior" not in captured.err

    def test_every_published_file_scanned_passes(self, tmp_path):
        target = _target(tmp_path)
        (target.dest_dir / "a.py").write_text("print('clean')\n", encoding="utf-8")
        (target.dest_dir / "README.md").write_text("# clean\n", encoding="utf-8")
        section = {"file_surface": {"include_extensions": ["*.py", "*.md"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True

    def test_ratified_exception_is_visible_but_not_a_failure(self, tmp_path, monkeypatch, capsys):
        target = _target(tmp_path)
        (target.dest_dir / "depersonalize-identity.example.yaml").write_text(
            "# agent-klabauter\n", encoding="utf-8"
        )
        section = {
            "file_surface": {
                "include_extensions": ["*.yaml"],
                "exclude_globs": ["*depersonalize*"],
            }
        }
        monkeypatch.setattr(
            publish,
            "_load_unscanned_exceptions",
            lambda: {
                "depersonalize-identity.example.yaml": "Example config file, intentionally raw -- ratified 2026-08-05."
            },
        )

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is True
        captured = capsys.readouterr()
        assert "NOTE" in captured.err
        assert "DELIBERATE exclusion" in captured.err
        assert "ratified 2026-08-05" in captured.err

    def test_malformed_exception_entry_fails_closed(self, tmp_path, monkeypatch, capsys):
        target = _target(tmp_path)
        (target.dest_dir / "a.txt").write_text("x\n", encoding="utf-8")
        section = {"file_surface": {"include_extensions": ["*.py"]}}

        def _raise():
            raise ValueError("entry missing 'reason'")

        monkeypatch.setattr(publish, "_load_unscanned_exceptions", _raise)

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=False
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "unscanned-published check unavailable" in captured.err

    def test_target_filtered_run_still_hard_fails(self, tmp_path, capsys):
        target = _target(tmp_path)
        (target.dest_dir / "asset.bin").write_bytes(b"\x00binary")
        section = {"file_surface": {}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)], target_filtered=True
        )
        assert ok is False
        captured = capsys.readouterr()
        assert "FAILED" in captured.err
        assert "advisory" not in captured.err

    def test_visited_files_by_repo_root_catches_file_never_actually_visited(self, tmp_path):
        """The unscanned-published guard-hole fix (cross-repo/inbox "the store is
        ours and inject bypasses the sweep" follow-on): when the caller supplies
        `visited_files_by_repo_root`, a published file that is ELIGIBLE under the
        row's file_surface params but was never actually recorded as visited (e.g.
        an injected file that landed after the real sweep already ran) is a hard
        failure -- the exact gap the pre-fix re-derivation could not see, because
        re-deriving eligibility at check time cannot tell "visited" from "merely
        matches the same params right now" apart."""
        target = _target(tmp_path)
        (target.dest_dir / "scrubbed.py").write_text("print('clean')\n", encoding="utf-8")
        (target.dest_dir / "injected-but-never-scrubbed.py").write_text(
            "print('raw')\n", encoding="utf-8"
        )
        section = {"file_surface": {"include_extensions": ["*.py"]}}
        repo_root = publish._dest_repo_root(target.dest_dir) or target.dest_dir

        # Only "scrubbed.py" was actually visited this run -- the other file is
        # published (on disk) and ELIGIBLE (matches *.py) but was never recorded.
        visited_files_by_repo_root = {repo_root: {target.dest_dir / "scrubbed.py"}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)],
            target_filtered=False,
            visited_files_by_repo_root=visited_files_by_repo_root,
        )
        assert ok is False

    def test_visited_files_by_repo_root_passes_when_every_published_file_recorded(self, tmp_path):
        target = _target(tmp_path)
        (target.dest_dir / "scrubbed.py").write_text("print('clean')\n", encoding="utf-8")
        section = {"file_surface": {"include_extensions": ["*.py"]}}
        repo_root = publish._dest_repo_root(target.dest_dir) or target.dest_dir

        visited_files_by_repo_root = {repo_root: {target.dest_dir / "scrubbed.py"}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)],
            target_filtered=False,
            visited_files_by_repo_root=visited_files_by_repo_root,
        )
        assert ok is True

    def test_visited_files_by_repo_root_never_merged_with_eligibility_rederivation(self, tmp_path):
        target = _target(tmp_path)
        (target.dest_dir / "eligible_but_unvisited.py").write_text("print('x')\n", encoding="utf-8")
        section = {"file_surface": {"include_extensions": ["*.py"]}}
        repo_root = publish._dest_repo_root(target.dest_dir) or target.dest_dir

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(target, section)],
            target_filtered=False,
            visited_files_by_repo_root={repo_root: set()},
        )
        assert ok is False

    def test_multiple_rows_same_repo_root_union_scanned_sets(self, tmp_path):
        """Two rows sharing a repo root (a subdir row + a toplevel row) with
        DIFFERENT file_surface params -- a file only one row's params would
        catch must still count as scanned (union, not per-row exclusivity)."""
        src = tmp_path / "src"
        src.mkdir()
        repo_root = tmp_path / "dst"
        repo_root.mkdir()
        (repo_root / ".git").mkdir()
        sub_dir = repo_root / "sub"
        sub_dir.mkdir()
        (sub_dir / "only_yaml_row_catches.yaml").write_text("x: 1\n", encoding="utf-8")

        row_a = publish.ResolvedTarget(name="a", mode="mirror", source_dir=src, dest_dir=sub_dir)
        section_a = {"file_surface": {"include_extensions": ["*.py"]}}
        row_b = publish.ResolvedTarget(name="b", mode="flat-mirror", source_dir=src, dest_dir=repo_root)
        section_b = {"file_surface": {"include_extensions": ["*.yaml"]}}

        ok = publish.dispatch_end_of_run_unscanned_published_check(
            [(row_a, section_a), (row_b, section_b)], target_filtered=False
        )
        assert ok is True


class TestLoadUnscannedExceptions:
    def test_absent_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(publish, "_UNSCANNED_EXCEPTIONS_PATH", tmp_path / "absent.yaml")
        assert publish._load_unscanned_exceptions() == {}

    def test_well_formed_entry_loads(self, tmp_path, monkeypatch):
        p = tmp_path / "exceptions.yaml"
        p.write_text(
            "exceptions:\n  - path: \"a/b.txt\"\n    reason: \"ratified example\"\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(publish, "_UNSCANNED_EXCEPTIONS_PATH", p)
        assert publish._load_unscanned_exceptions() == {"a/b.txt": "ratified example"}

    def test_missing_reason_raises(self, tmp_path, monkeypatch):
        p = tmp_path / "exceptions.yaml"
        p.write_text("exceptions:\n  - path: \"a/b.txt\"\n", encoding="utf-8")
        monkeypatch.setattr(publish, "_UNSCANNED_EXCEPTIONS_PATH", p)
        with pytest.raises(ValueError):
            publish._load_unscanned_exceptions()

    def test_missing_path_raises(self, tmp_path, monkeypatch):
        p = tmp_path / "exceptions.yaml"
        p.write_text("exceptions:\n  - reason: \"no path given\"\n", encoding="utf-8")
        monkeypatch.setattr(publish, "_UNSCANNED_EXCEPTIONS_PATH", p)
        with pytest.raises(ValueError):
            publish._load_unscanned_exceptions()

    def test_real_repo_exceptions_file_has_only_ratified_entries(self):
        """Sanity check against the REAL, checked-in exceptions file (not a
        fixture): every entry present is one that has been admitted on the
        record, and no other.

        The bar is no longer a human signature per entry. That rule was retired
        by PM ruling on 2026-09-02 -- unenforceable in substance, since an entry
        could be added with none and nothing would know, and in practice it left
        a load-bearing entry (the door name map, entry 4) sitting unmarked and
        holding a publish round open while nobody was available to be the
        required human. What replaced it is a STRUCTURAL bar the EM discharges
        on the record: name why the sweep could not have visited this file, in
        terms that survive the file being renamed. See the exceptions file's own
        header for the two admissible shapes.

        Entry 1, `.github/scripts/check-persona-names.py`, ADR'd as AC4/AC5 of
        docs/plans/2026-08-03-mirror-native-content-homed-and-injected.md (the
        checker must never scrub itself).

        Entry 2, `bin/depersonalize-identity.example.yaml`, was Group B of
        state/audits/2026-08-05-first-full-payload-identity-findings.md and
        stayed deliberately UNRATIFIED until coordinator-content-repo's EM and PM confirmed
        the exclusion (cross-repo/inbox/2026-08-05-coordinator-content-repo-em-three-publish-
        gates-block-the-4-0-0-percolate.md): the file is the per-operator
        identity-rewrite data-file TEMPLATE, whose body is worked substitution
        examples, so the depersonalize transform would rewrite its own
        illustrative values. Note the path form -- destination-repo-root-
        relative (`bin/...`, not `coordinator/bin/...`), which is what
        `dispatch_end_of_run_unscanned_published_check` compares against; the
        `coordinator/`-prefixed form would load fine and match nothing.

        Entry 4, `coordinator/bin/published-name-map.json`, is the door-facing
        src->published basename map, admitted at EM level on 2026-09-02. It
        reaches the same disposition as entry 3 by the other admissible route:
        the binary has no text surface for the sweep to visit, whereas this file
        does not yet EXIST when the sweep runs -- it is generated from the
        rename manifest that sweep produces. Its keys are sha256 digests rather
        than source basenames precisely so that shipping it leaks no scrub-list
        codename; keyed literally it fail-closed the residual-pattern check and
        with it the whole publish route.

        Entry 3, `coordinator_core/warm/door/door.exe`, is the prebuilt
        warm-door client (landed 2026-08-21 in 33abaf951). It differs in KIND
        from entries 1 and 2: those are text files deliberately held back from
        a transform that would corrupt them, whereas this is a compiled binary
        with no text surface for the transform to visit at all -- "unscanned"
        is the only possible outcome, not a routing decision. Ratified at EM
        level on 2026-08-21 by agent-klabauter-em during the scaffold-resolution
        close, when this check fail-closed every publish round on the box, with
        the binary's own author (session 1c9c881e) confirming in writing both
        load-bearing premises: that it is deliberately shipped prebuilt rather
        than built downstream (the mirror is consumed by boxes with no C
        toolchain, and the door sits on the invocation hot path), and that its
        identity rides the sibling `door.exe.provenance.json` -- door.c's
        SHA-256, compiler, version, verified by `build.py --verify` -- rather
        than any in-band token a substitution pass would need to rewrite.

        The authority splits in two, and the halves sit at different levels.
        That a BINARY invocation surface may exist in the published set at all
        is reported to be a PM decision of 2026-08-21 ("everything is on the
        table ... we can even switch our invocation surface to Rust if that's
        what it takes, or even goddamn binary itself"). That it ships PREBUILT
        rather than built downstream, and that its identity rides a provenance
        sidecar, are EM-level implementation of that authorised direction.

        Attribution, so a reader can weigh it: the PM quote reaches this record
        via the door's own author (session 1c9c881e) relaying it to
        agent-klabauter-em during the 2026-08-21 close, not from a decision
        record this test's author read. It is second-hand and marked as such --
        an ADR or a `docs/decisions/` entry would retire the qualifier and is
        worth writing if this list keeps growing. What is NOT second-hand: the
        gate fail-closed every publish round on the box until this entry
        landed, and the round then completed 9/9 with the mirror committing at
        1a35ac6370fc.

        For whoever generalises this: key the disposition on WHY a file is
        unswept -- a binary artifact cannot carry in-band repo tokens, so
        sweeping it is meaningless rather than merely skipped -- rather than on
        a filename list. A POSIX twin of the door would hit this same gate, and
        a list keyed on names re-litigates the same question per artifact until
        it becomes the thing nobody dares prune."""
        loaded = publish._load_unscanned_exceptions()
        assert set(loaded) == {
            ".github/scripts/check-persona-names.py",
            "bin/depersonalize-identity.example.yaml",
            "coordinator_core/warm/door/door.exe",
            "coordinator/bin/published-name-map.json",
        }
        assert "AC4" in loaded[".github/scripts/check-persona-names.py"]
        assert "AC5" in loaded[".github/scripts/check-persona-names.py"]
