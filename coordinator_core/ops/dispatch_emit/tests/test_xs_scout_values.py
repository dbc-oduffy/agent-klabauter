"""xs_scout_values: cheap local facts that say XS supply the scout values; anything ambiguous leaves the size agent."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import xs_scout_values as mod
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.xs_scout_values import xs_scout_values

ASK = "In pkg/foo.py make `compute_total` ignore negative amounts."


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "foo.py").write_text("def compute_total(xs):\n    return sum(xs)\n", encoding="utf-8")
    (tmp_path / "pkg" / "tests" / "test_foo.py").write_text("def test_it():\n    assert True\n", encoding="utf-8")
    (tmp_path / "pkg" / "lonely.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "-c", "user.email=a@b", "-c", "user.name=t", "add", ".")
    _git(tmp_path, "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "init")
    return tmp_path


def test_a_small_named_ask_with_an_adjacent_test_yields_xs_values(repo: Path) -> None:
    values = xs_scout_values(str(repo), ASK)
    assert values is not None
    assert values["tshirt"] == "XS"
    assert values["writes"] == ["pkg/foo.py"]
    assert values["name"] == "foo"
    assert "tests covering touched files pass" in values["exit_criterion"]
    assert set(values) >= {"tshirt", "intent", "name", "premise_provenance", "premise_evidence", "exit_criterion", "writes"}


NEW_FILES_ASK = (
    "Create pkg/settings.json holding the route bounds, plus two tests: "
    "pkg/tests/test_settings_shape.py and pkg/tests/test_settings_bounds.py."
)


def test_one_new_config_file_plus_two_new_tests_is_xs_never_m(repo: Path) -> None:
    values = xs_scout_values(str(repo), NEW_FILES_ASK)
    assert values is not None
    assert values["tshirt"] == "XS"
    assert values["writes"] == [
        "pkg/settings.json",
        "pkg/tests/test_settings_shape.py",
        "pkg/tests/test_settings_bounds.py",
    ]
    assert not any((repo / p).exists() for p in values["writes"])


def test_new_files_with_no_named_test_or_under_a_missing_directory_return_none(repo: Path) -> None:
    assert xs_scout_values(str(repo), "Create pkg/settings.json holding the route bounds.") is None
    assert xs_scout_values(str(repo), "Create nodir/settings.json plus nodir/tests/test_settings.py.") is None


def test_an_existing_directory_token_is_not_a_new_file(repo: Path) -> None:
    assert xs_scout_values(str(repo), "In pkg/tests add cases.") is None


def test_it_stays_inside_the_500ms_cpu_bar(repo: Path) -> None:
    started = time.process_time()
    assert xs_scout_values(str(repo), ASK) is not None
    assert time.process_time() - started < 0.5


def test_a_spent_process_time_budget_returns_none_and_a_wall_clock_stall_does_not(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter(range(0, 1000))
    monkeypatch.setattr(mod.time, "process_time", lambda: next(ticks))
    assert xs_scout_values(str(repo), ASK) is None
    monkeypatch.undo()
    monkeypatch.setattr(mod.time, "monotonic", lambda: 10**9)
    assert xs_scout_values(str(repo), ASK) is not None


@pytest.mark.parametrize(
    "ask",
    [
        "In pkg/lonely.py set x to 2.",
        "Fix the thing.",
        "In pkg/foo.py refactor `compute_total`.",
        "In pkg/foo.py make `compute_total` ignore negatives. " + "x" * 1600,
        "In pkg/missing.py do something.",
    ],
    ids=["no-adjacent-test", "no-named-path", "broad-wording", "oversized-ask", "unnamed-existing-file"],
)
def test_ambiguous_asks_return_none(repo: Path, ask: str) -> None:
    assert xs_scout_values(str(repo), ask) is None


def test_a_sensitive_surface_returns_none(repo: Path) -> None:
    (repo / "pkg" / "hooks").mkdir()
    (repo / "pkg" / "hooks" / "gate.py").write_text("y = 1\n", encoding="utf-8")
    (repo / "pkg" / "tests" / "test_gate.py").write_text("def test_it():\n    pass\n", encoding="utf-8")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=t", "add", ".")
    assert xs_scout_values(str(repo), "In pkg/hooks/gate.py set y to 2.") is None


def _add_module_with_test(repo: Path, module_rel: str, test_rel: str) -> None:
    for rel in (module_rel, test_rel):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("y = 1\n", encoding="utf-8")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=t", "add", ".")


@pytest.mark.parametrize(
    "module_rel, test_rel",
    [
        ("pkg/async_hook_status.py", "pkg/tests/test_async_hook_status.py"),
        ("pkg/guard_xs_lane.py", "pkg/tests/test_guard_xs_lane.py"),
        ("pkg/install_probe.py", "pkg/tests/test_install_probe.py"),
        ("pkg/security_scan.py", "pkg/tests/test_security_scan.py"),
    ],
    ids=["hook", "guard", "install", "secur"],
)
def test_an_engine_file_named_for_a_sensitive_word_still_sizes_xs(repo: Path, module_rel: str, test_rel: str) -> None:
    _add_module_with_test(repo, module_rel, test_rel)
    values = xs_scout_values(str(repo), f"Fix the stale branch in {module_rel} and add a test.")
    assert values is not None and values["tshirt"] == "XS"
    assert values["writes"] == [module_rel]


@pytest.mark.parametrize(
    "module_rel, test_rel",
    [
        ("pkg/hooks/x.py", "pkg/tests/test_x.py"),
        ("pkg/guards/x.py", "pkg/tests/test_x.py"),
        ("pkg/doctrine_rules.py", "pkg/tests/test_doctrine_rules.py"),
        ("pkg/doctrine/x.py", "pkg/tests/test_x.py"),
    ],
    ids=["hooks-dir", "guards-dir", "doctrine-file", "doctrine-dir"],
)
def test_an_apm_surface_path_still_returns_none(repo: Path, module_rel: str, test_rel: str) -> None:
    _add_module_with_test(repo, module_rel, test_rel)
    assert xs_scout_values(str(repo), f"Fix the stale branch in {module_rel} and add a test.") is None


def test_an_oversized_file_returns_none(repo: Path) -> None:
    (repo / "pkg" / "foo.py").write_text("a = 1\n" * (mod.MAX_FILE_LINES + 1), encoding="utf-8")
    assert xs_scout_values(str(repo), ASK) is None


def test_a_widely_referenced_symbol_returns_none(repo: Path) -> None:
    for i in range(mod.MAX_SYMBOL_HIT_FILES + 1):
        (repo / "pkg" / f"user_{i}.py").write_text("compute_total([])\n", encoding="utf-8")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=t", "add", ".")
    assert xs_scout_values(str(repo), ASK) is None


def test_the_symbol_grep_is_scoped_to_the_named_top_level_entries(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    real = mod.run_git

    def spy(args, **kwargs):
        seen.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(mod, "run_git", spy)
    assert xs_scout_values(str(repo), ASK) is not None
    grep = [a for a in seen if a and a[0] == "grep"]
    assert len(grep) == 1
    assert grep[0][grep[0].index("--") + 1:] == ["pkg"]


def _stage(repo: Path, *rels: str) -> None:
    for rel in rels:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x = 1\n", encoding="utf-8")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=t", "add", *rels)


def test_adjacent_tests_beside_the_source_and_under_an_ancestor_tests_directory_are_found(repo: Path) -> None:
    _stage(repo, "pkg/test_foo_extra.py", "pkg/foo_test.py", "pkg/foo.spec.js", "pkg/deep/foo.py",
           "pkg/tests/nested/test_foo_deep.py", "tests/test_foo_root.py", "pkg/test_other.py", "pkg/tests/test_other.py")
    assert mod._adjacent_tests(repo, ["pkg/foo.py"]) == [
        "pkg/foo.spec.js", "pkg/foo_test.py", "pkg/test_foo_extra.py", "pkg/tests/nested/test_foo_deep.py",
        "pkg/tests/test_foo.py", "tests/test_foo_root.py",
    ]
    assert mod._adjacent_tests(repo, ["pkg/lonely.py"]) == []
    assert mod._adjacent_tests(repo, ["pkg/FOO.py"]) == []


def test_an_untracked_or_deleted_test_is_not_returned(repo: Path) -> None:
    (repo / "pkg" / "test_foo_untracked.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "pkg" / "tests" / "test_foo.py").unlink()
    assert mod._adjacent_tests(repo, ["pkg/foo.py"]) == []
    assert xs_scout_values(str(repo), ASK) is None


def test_an_unreadable_index_returns_no_tests_so_the_size_agent_runs(repo: Path) -> None:
    (repo / ".git" / "index").write_bytes(b"not an index")
    assert mod._adjacent_tests(repo, ["pkg/foo.py"]) == []
    assert xs_scout_values(str(repo), ASK) is None


def test_a_root_with_no_git_directory_has_no_adjacent_tests(tmp_path: Path) -> None:
    (tmp_path / "foo.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "test_foo.py").write_text("x = 1\n", encoding="utf-8")
    assert mod._adjacent_tests(tmp_path, ["foo.py"]) == []


def test_adjacent_tests_spawn_nothing_and_glob_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a, **_k):
        raise AssertionError("spawned")

    def guarded(real):
        def walk(self, *a, **k):
            if repo in (self, *self.parents) and ".git" not in self.parts:
                raise AssertionError(f"walked {self}")
            return real(self, *a, **k)

        return walk

    for name in ("Popen", "run"):
        monkeypatch.setattr(subprocess, name, refuse)
    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, guarded(getattr(Path, name)))
    assert mod._adjacent_tests(repo, ["pkg/foo.py"]) == ["pkg/tests/test_foo.py"]


def test_a_missing_repo_returns_none(tmp_path: Path) -> None:
    assert xs_scout_values(str(tmp_path / "nope"), ASK) is None


def _stub_wrap(_text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose(repo: Path, prompt: str, monkeypatch: pytest.MonkeyPatch) -> str:
    real = xs_scout_values
    monkeypatch.setattr(mod, "xs_scout_values", lambda _root, ask: real(str(repo), ask))
    return compose_ask_script(
        repo_root="REPO", prompt=prompt, sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW,
    )


def test_an_xs_ask_composes_the_minimal_script_with_no_size_agent(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(repo, ASK, monkeypatch)
    assert '"tshirt": "XS"' in script
    assert "label:'size'" not in script
    # executor, reviewer, and the conditional legs: stage read, ledger replan, verdict relay
    assert script.count("agent(") == 5


def test_an_ambiguous_ask_carries_no_default_so_the_size_agent_runs(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(repo, "In pkg/lonely.py set x to 2.", monkeypatch)
    assert "_keptScout" in script and ") : null;\n  const _namedSettled" in script
    xs = _compose(repo, ASK, monkeypatch)
    assert '"tshirt": "XS"' in xs and ") : null;\n  const _namedSettled" not in xs


def test_more_source_files_than_the_bound_return_none(repo: Path) -> None:
    names = [f"pkg/mod_{i}.py" for i in range(mod.MAX_SOURCE_FILES + 1)]
    for n in names:
        (repo / n).write_text("x = 1\n", encoding="utf-8")
    assert xs_scout_values(str(repo), "In " + ", ".join(names) + " set x to 2.") is None


def test_a_total_line_count_past_the_bound_returns_none(repo: Path) -> None:
    per_file = mod.MAX_FILE_LINES
    count = mod.MAX_TOTAL_LINES // per_file + 1
    names = [f"pkg/big_{i}.py" for i in range(count)]
    for n in names:
        (repo / n).write_text("a = 1\n" * per_file, encoding="utf-8")
    assert count <= mod.MAX_SOURCE_FILES
    assert xs_scout_values(str(repo), "In " + ", ".join(names) + " set a to 2.") is None


def test_more_named_symbols_than_the_bound_are_truncated(repo: Path) -> None:
    syms = [f"`symbol_{i}`" for i in range(mod.MAX_SYMBOLS + 2)]
    values = xs_scout_values(str(repo), "In pkg/foo.py rename " + ", ".join(syms) + ".")
    assert values is not None
    assert f"{mod.MAX_SYMBOLS} named symbol(s)" in values["premise_evidence"]


R66_ASK = (
    "Retrieval-log rows look wrong when a search comes back with an empty keyed result. "
    "`_served_row_count` in `pkg/audit.py` has a docstring that says one thing, and the test in "
    "`pkg/tests/test_audit.py` asserts another. I do not know which is right.\n\n"
    "Work out what the logged count should be and make the code, its docstring and the test say the same thing."
)


@pytest.fixture()
def audit_repo(repo: Path) -> Path:
    (repo / "pkg" / "audit.py").write_text("def _served_row_count(d):\n    return 0\n", encoding="utf-8")
    (repo / "pkg" / "tests" / "test_audit.py").write_text("def test_it():\n    pass\n", encoding="utf-8")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "audit")
    return repo


def test_a_judgement_ask_for_one_module_plus_its_test_sizes_xs_though_a_path_says_audit(audit_repo: Path) -> None:
    values = xs_scout_values(str(audit_repo), R66_ASK)
    assert values is not None and values["tshirt"] == "XS"
    assert values["writes"] == ["pkg/audit.py", "pkg/tests/test_audit.py"]


def test_audit_as_a_prose_word_and_a_two_source_module_ask_with_an_audit_path_stay_none(audit_repo: Path) -> None:
    assert xs_scout_values(str(audit_repo), R66_ASK + " Also audit the callers.") is None
    two = R66_ASK + " Also change `pkg/lonely.py`."
    assert xs_scout_values(str(audit_repo), two) is None
    assert xs_scout_values(str(audit_repo), "In pkg/foo.py refactor `compute_total`.") is None


def test_a_path_with_a_glued_prompt_pointer_is_written_as_the_real_file(repo: Path) -> None:
    (repo / "coordinator_core").mkdir()
    (repo / "coordinator_core" / "test_machine_resolver.py").write_text("x = 1\n", encoding="utf-8")
    ask = (
        "Fix 'python -m pytest coordinator_core/test_machine_resolver.pyRead D:/.../prompts/p-4eb09a10.md "
        "in full and follow it as the rest of this brief.'."
    )
    values = xs_scout_values(str(repo), ask)
    assert values is not None
    assert values["writes"] == ["coordinator_core/test_machine_resolver.py"]


def test_a_slash_word_without_a_file_extension_is_prose_for_the_broad_wording_check(audit_repo: Path) -> None:
    assert xs_scout_values(str(audit_repo), R66_ASK + " Do the overhaul/rewrite later.") is None
