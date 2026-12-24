
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import pytest

try:
    import yaml as _yaml
    _YAML_AVAILABLE = True
except ImportError:
    _yaml = None  # type: ignore[assignment]
    _YAML_AVAILABLE = False

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _script_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "coordinator-lesson-promote.py")


def _python() -> str:
    return sys.executable


def _run_cli(args: list[str], env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess:
    """Invoke the CLI as a subprocess.

    Always drives via `python <script>` — the script has no .py extension and is
    not directly executable on Windows. Same pattern as test_cross_repo_memo.py.

    A None value in `env` UNSETS that key for the child process rather than
    setting it to the empty string — load-bearing for ambient vars like
    REPO_CONTENT_ROOT (exported into every login shell per the install surface):
    an explicitly-empty-string override is NOT equivalent to "absent" for every
    downstream consumer (the real `machine-local` binary treats them
    differently), so a real absence must be a real dict-key removal.
    """
    effective_env = {**os.environ}
    if env:
        for key, value in env.items():
            if value is None:
                effective_env.pop(key, None)
            else:
                effective_env[key] = value
    outbox = effective_env.get("LESSON_PROMOTE_OUTBOX_ROOT")
    if outbox:
        os.makedirs(outbox, exist_ok=True)
    return subprocess.run(
        [_python(), _script_path()] + args,
        env=effective_env,
        capture_output=True,
        text=True,
    )


def _wiki_root_with(tmpdir: str, *names: str) -> str:
    """Seed a synthetic central-wiki inventory directory with the given filenames.

    Returns the directory path, suitable for LESSON_PROMOTE_WIKI_ROOT — this is the
    A7-validation-isolation counterpart to LESSON_PROMOTE_OUTBOX_ROOT: it lets tests
    exercise --target-wiki validation against a known, disposable inventory instead
    of depending on a real coordinator-content-repo checkout being present on the test runner.
    """
    wiki_dir = os.path.join(tmpdir, "wiki-inventory")
    os.makedirs(wiki_dir, exist_ok=True)
    for name in names:
        with open(os.path.join(wiki_dir, name), "w", encoding="utf-8") as fh:
            fh.write("# stub\n")
    return wiki_dir


def _parse_yaml_file(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        if _YAML_AVAILABLE:
            try:
                parsed = _yaml.safe_load(content)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return _minimal_yaml_parse(content)
    except OSError as exc:
        raise RuntimeError(f"could not read YAML file {path}: {exc}") from exc


def _minimal_yaml_parse(content: str) -> dict:
    result: dict = {}
    lines = content.splitlines()
    i = 0
    while i < len(lines) and lines[i].strip() == "---":
        i += 1

    while i < len(lines):
        line = lines[i]
        if line.strip() == "---":
            break
        if ":" in line and not line.startswith(" "):
            key, _, rest = line.partition(":")
            key = key.strip()
            value = rest.strip()
            if value in ("|", "|-"):
                block_lines = []
                i += 1
                while i < len(lines) and (lines[i].startswith("  ") or lines[i].strip() == ""):
                    block_lines.append(lines[i][2:] if lines[i].startswith("  ") else "")
                    i += 1
                result[key] = "\n".join(block_lines).rstrip("\n")
                continue
            elif value.startswith('"'):
                inner = value[1:]
                if inner.endswith('"'):
                    inner = inner[:-1]
                result[key] = inner.replace('\\"', '"').replace("\\\\", "\\")
            else:
                result[key] = value
        i += 1
    return result


def test_help_exits_zero() -> None:
    name = "Test 1 — --help exits 0 with non-empty stdout"
    result = _run_cli(["--help"])
    if result.returncode != 0:
        raise AssertionError(f"{name}: " + (f"--help exited {result.returncode}, expected 0"))
    if not result.stdout.strip():
        raise AssertionError(f"{name}: " + ("--help produced empty stdout"))


def test_missing_title_fails() -> None:
    name = "Test 2 — missing --title → exit non-zero, stderr names field"
    with tempfile.TemporaryDirectory() as tmpdir:
        result = _run_cli(
            [
                "--body", "some body",
                "--change-kind", "doctrine-edit",
                "--target-wiki", "docs/wiki/some.md",
            ],
            env={"LESSON_PROMOTE_OUTBOX_ROOT": os.path.join(tmpdir, "state", "lessons-outbox")},
        )
    if result.returncode == 0:
        raise AssertionError(f"{name}: " + ("expected non-zero exit for missing --title; got 0"))
    combined = result.stdout + result.stderr
    if "title" not in combined.lower():
        raise AssertionError(f"{name}: " + (f"error output does not name 'title'. stderr: {result.stderr!r}"))


def test_missing_change_kind_fails() -> None:
    name = "Test 3 — missing --change-kind → exit non-zero, stderr names field"
    with tempfile.TemporaryDirectory() as tmpdir:
        result = _run_cli(
            [
                "--title", "some title",
                "--body", "some body",
                "--target-wiki", "docs/wiki/some.md",
            ],
            env={"LESSON_PROMOTE_OUTBOX_ROOT": os.path.join(tmpdir, "state", "lessons-outbox")},
        )
    if result.returncode == 0:
        raise AssertionError(f"{name}: " + ("expected non-zero exit for missing --change-kind; got 0"))
    combined = result.stdout + result.stderr
    if "change-kind" not in combined.lower() and "change_kind" not in combined.lower():
        raise AssertionError(f"{name}: " + (f"error output does not name 'change-kind'. stderr: {result.stderr!r}"))


def test_invalid_change_kind_fails() -> None:
    name = "Test 4 — invalid --change-kind → exit non-zero, stderr names valid enum values"
    with tempfile.TemporaryDirectory() as tmpdir:
        result = _run_cli(
            [
                "--title", "some title",
                "--body", "some body",
                "--change-kind", "bogus",
                "--target-wiki", "docs/wiki/some.md",
            ],
            env={"LESSON_PROMOTE_OUTBOX_ROOT": os.path.join(tmpdir, "state", "lessons-outbox")},
        )
    if result.returncode == 0:
        raise AssertionError(f"{name}: " + ("expected non-zero exit for invalid --change-kind; got 0"))
    combined = result.stdout + result.stderr
    if "doctrine-edit" not in combined:
        raise AssertionError(f"{name}: " + (f"error output should name valid enum values (e.g. 'doctrine-edit'). stderr: {result.stderr!r}"))


_REQUIRED_SCHEMA_FIELDS = ("id", "created", "from_repo", "title", "body", "change_kind", "target_wiki")


def test_valid_invocation_writes_yaml() -> None:
    name = "Test 5 — valid invocation → exit 0, one YAML file with required fields"
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "executor-discipline.md")
        result = _run_cli(
            [
                "--title", "Lesson about executor retries",
                "--body", "Executors should not retry after structural failure.",
                "--change-kind", "doctrine-edit",
                "--target-wiki", "docs/wiki/executor-discipline.md",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"CLI exited {result.returncode}: {result.stderr!r}"))

        if not os.path.isdir(outbox):
            raise AssertionError(f"{name}: " + (f"outbox directory not created: {outbox}"))

        yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
        if len(yaml_files) != 1:
            raise AssertionError(f"{name}: " + (f"expected exactly 1 YAML file; found {len(yaml_files)}: {yaml_files}"))

        yaml_path = os.path.join(outbox, yaml_files[0])
        try:
            parsed = _parse_yaml_file(yaml_path)
        except RuntimeError as exc:
            raise AssertionError(f"{name}: " + (f"YAML parse error: {exc}"))

        missing = [f for f in _REQUIRED_SCHEMA_FIELDS if f not in parsed]
        if missing:
            raise AssertionError(f"{name}: " + (f"YAML missing required fields: {missing}. Parsed: {parsed}"))


def test_roundtrip_field_values() -> None:
    name = "Test 6 — roundtrip: all passed field values preserved in YAML"
    title = "Roundtrip test lesson title"
    body = "This is the roundtrip lesson body prose."
    change_kind = "wiki-append"
    target_wiki = "docs/wiki/roundtrip-test.md"
    scope_tags = "executor,plan-authoring"
    evidence = "abc1234def5678"

    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "roundtrip-test.md")
        result = _run_cli(
            [
                "--title", title,
                "--body", body,
                "--change-kind", change_kind,
                "--target-wiki", target_wiki,
                "--scope-tags", scope_tags,
                "--evidence", evidence,
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"CLI exited {result.returncode}: {result.stderr!r}"))

        yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
        if len(yaml_files) != 1:
            raise AssertionError(f"{name}: " + (f"expected 1 YAML file; got {len(yaml_files)}"))

        yaml_path = os.path.join(outbox, yaml_files[0])
        try:
            parsed = _parse_yaml_file(yaml_path)
        except RuntimeError as exc:
            raise AssertionError(f"{name}: " + (f"YAML parse error: {exc}"))

        checks = [
            ("title", title),
            ("body", body),
            ("change_kind", change_kind),
            ("target_wiki", target_wiki),
            ("evidence", evidence),
        ]
        for field, expected in checks:
            got = parsed.get(field)
            if got != expected:
                raise AssertionError(f"{name}: " + (f"field {field!r}: expected {expected!r}, got {got!r}"))

        entry_id = parsed.get("id", "")
        if not entry_id or len(entry_id) < 32:
            raise AssertionError(f"{name}: " + (f"id field looks wrong: {entry_id!r}"))

        created = parsed.get("created", "")
        if not created or "T" not in created:
            raise AssertionError(f"{name}: " + (f"created field looks wrong: {created!r}"))

        from_repo = parsed.get("from_repo", "")
        if not from_repo:
            raise AssertionError(f"{name}: " + ("from_repo field is empty"))


def test_schema_missing_fails_loud() -> None:
    """Test 7 — bad AGENT_KLABAUTER_ROOT (native schema seam unreachable) causes fail-loud exit.

    Rewired (de-node cutover, 480ad8f8): schema-cli.js — which honored
    COORDINATOR_SCHEMAS_DIR — was deleted with no legacy fallback; its parity
    successor coordinator_core/frontmatter/schema_cli.py does NOT support that
    override (documented negative-spec, see coordinator/tests/test_schema_cli.py
    and coordinator_core/frontmatter/schema_cli.py:55) — so it can no longer force
    a schema-load failure. An unresolvable AGENT_KLABAUTER_ROOT is schema.describe's own
    fail-loud trigger instead (mirrors coordinator/tests/test_lesson_promote_node_enum.py
    ::test_schema_load_failure_fails_loud, the sibling rewire for this exact class
    of test in this CLI's other pytest home).
    """
    name = "Test 7 — bad AGENT_KLABAUTER_ROOT: native schema seam unreachable → exit non-zero, stderr names error"
    with tempfile.TemporaryDirectory() as tmpdir:
        bad_agent_klabauter_root = os.path.join(tmpdir, "not-a-real-agent-klabauter-checkout")
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        result = _run_cli(
            [
                "--title", "some title",
                "--body", "some body",
                "--change-kind", "doctrine-edit",
                "--target-wiki", "docs/wiki/some.md",
            ],
            env={
                "COORDINATOR_ENGINE_ROOT": bad_agent_klabauter_root,
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "COORDINATOR_SETTINGS_HOME": os.path.join(tmpdir, "settings-home"),
            },
        )
        log_path = os.path.join(tmpdir, "settings-home", "state", "engine-unreachable.log")
        with open(log_path, encoding="utf-8") as fh:
            log = fh.read().lower()
    if result.returncode == 0:
        raise AssertionError(f"{name}: " + ("expected non-zero exit when AGENT_KLABAUTER_ROOT has no coordinator_core; got 0"))
    combined = (result.stdout + result.stderr).lower()
    if "coordinator engine" not in combined or ("schema" not in log and "coordinator_core" not in log):
        raise AssertionError(f"{name}: " + (f"error output names neither the schema nor the engine root. stderr: {result.stderr!r}"))


def test_multiline_body_roundtrip() -> None:
    name = "Test 8 — multi-line body roundtrip: |- header, exact bytes, no trailing newline"
    body_input = "First line.\nSecond line."

    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "roundtrip-multiline.md")
        body_path = os.path.join(tmpdir, "body.md")
        with open(body_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(body_input)
        result = _run_cli(
            [
                "--title", "Multiline body roundtrip lesson",
                "--body-file", body_path,
                "--change-kind", "wiki-append",
                "--target-wiki", "docs/wiki/roundtrip-multiline.md",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"CLI exited {result.returncode}: {result.stderr!r}"))

        if not os.path.isdir(outbox):
            raise AssertionError(f"{name}: " + (f"outbox directory not created: {outbox}"))

        yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
        if len(yaml_files) != 1:
            raise AssertionError(f"{name}: " + (f"expected exactly 1 YAML file; found {len(yaml_files)}: {yaml_files}"))

        yaml_path = os.path.join(outbox, yaml_files[0])

        with open(yaml_path, encoding="utf-8") as fh:
            raw = fh.read()
        if "body: |-" not in raw:
            raise AssertionError(f"{name}: " + (f"expected 'body: |-' (strip chomping) in raw YAML; got: {raw!r}"))

        try:
            parsed = _parse_yaml_file(yaml_path)
        except RuntimeError as exc:
            raise AssertionError(f"{name}: " + (f"YAML parse error: {exc}"))

        got_body = parsed.get("body", None)
        if got_body is None:
            raise AssertionError(f"{name}: " + ("body field missing from parsed YAML"))
        if got_body != body_input:
            raise AssertionError(f"{name}: " + (f"body roundtrip mismatch: expected {body_input!r}, got {got_body!r}. "
                f"(trailing newline indicates | clip chomping instead of |- strip chomping)"))


# `_force_doe_unresolvable_env()` used to live here — DELETED 2026-08-25, and
# deliberately not replaced. It claimed to make content_root() raise
# _DoeUnresolvable by unsetting REPO_CONTENT_ROOT and pointing
# MACHINE_LOCAL_IMPL at a nonexistent script. That was true when the registry
# rung spawned the `machine-local` CLI; it reads the registry in-process now,
# and five codename-free rungs have since been added below it. The helper
# therefore returned an env in which content_root() still resolved, and its only
# caller was asserting exit 3 against a box where the CLI exited 2.
#
# Do not rebuild it by adding more env keys: the same ladder carries
# coordinator_registry's import-time manifest bootstrap, so an env with every
# rung dead fails at IMPORT with an install-integrity error, never reaching the
# branch under test. Patch `content_root` in-process instead — see Test 13/14.


def _force_legacy_route_env(tmpdir: str) -> dict[str, str]:
    """AGENT_KLABAUTER_ROOT override pointing at a directory with no coordinator_core.invoke,
    forcing cc_invoke.route()'s State-1 (seam-absent) branch — the CLI's own
    legacy_fn write path — regardless of whether this agent-klabauter checkout is itself
    registered/importable on the machine running this test.
    """
    fake_root = os.path.join(tmpdir, "not-a-agent-klabauter-checkout")
    os.makedirs(fake_root, exist_ok=True)
    return {"COORDINATOR_ENGINE_ROOT": fake_root}


def test_target_wiki_not_in_inventory_fails() -> None:
    name = "Test 9 — --target-wiki not in inventory (wiki-new) → exit 2, stderr offers closest matches"
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "close-match.md", "another-wiki.md")
        result = _run_cli(
            [
                "--title", "some title",
                "--body", "some body",
                "--change-kind", "wiki-new",
                "--target-wiki", "clos-match",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
    if result.returncode != 2:
        raise AssertionError(f"{name}: " + (f"expected exit 2; got {result.returncode}. stderr: {result.stderr!r}"))
    if "close-match.md" not in result.stderr:
        raise AssertionError(f"{name}: " + (f"stderr does not offer the closest match 'close-match.md': {result.stderr!r}"))
    if os.path.isdir(outbox) and os.listdir(outbox):
        raise AssertionError(f"{name}: " + ("outbox has entries but validation should have rejected before any write"))


def test_allow_new_wiki_bypasses_validation() -> None:
    name = "Test 10 — --allow-new-wiki bypasses inventory check for a genuine new-wiki target"
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "unrelated.md")
        result = _run_cli(
            [
                "--title", "Introduce a brand new wiki",
                "--body", "This lesson introduces a concept with no existing wiki home.",
                "--change-kind", "wiki-new",
                "--target-wiki", "docs/wiki/brand-new-wiki.md",
                "--allow-new-wiki",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"CLI exited {result.returncode}: {result.stderr!r}"))
        yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
        if len(yaml_files) != 1:
            raise AssertionError(f"{name}: " + (f"expected exactly 1 YAML file; found {len(yaml_files)}: {yaml_files}"))


def test_target_wiki_unknown_bypasses_validation() -> None:
    name = "Test 11 — --target-wiki 'unknown' bypasses inventory check (schema sentinel)"
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "unrelated.md")
        result = _run_cli(
            [
                "--title", "Lesson with no resolved wiki target yet",
                "--body", "Classifier could not resolve a central-wiki target.",
                "--change-kind", "doctrine-edit",
                "--target-wiki", "unknown",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"CLI exited {result.returncode}: {result.stderr!r}"))
        yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
        if len(yaml_files) != 1:
            raise AssertionError(f"{name}: " + (f"expected exactly 1 YAML file; found {len(yaml_files)}: {yaml_files}"))
        yaml_path = os.path.join(outbox, yaml_files[0])
        try:
            parsed = _parse_yaml_file(yaml_path)
        except RuntimeError as exc:
            raise AssertionError(f"{name}: " + (f"YAML parse error: {exc}"))
        if parsed.get("target_wiki") != "unknown":
            raise AssertionError(f"{name}: " + (f"expected target_wiki 'unknown'; got {parsed.get('target_wiki')!r}"))


def test_target_wiki_normalization_collapses_equivalent_forms() -> None:
    name = "Test 12 — target_wiki normalization: bare/.md/canonical forms all collapse identically"
    variants = ["concurrent-em-hazards", "concurrent-em-hazards.md", "docs/wiki/concurrent-em-hazards.md"]
    expected = "docs/wiki/concurrent-em-hazards.md"
    for variant in variants:
        with tempfile.TemporaryDirectory() as tmpdir:
            outbox = os.path.join(tmpdir, "state", "lessons-outbox")
            wiki_root = _wiki_root_with(tmpdir, "concurrent-em-hazards.md")
            result = _run_cli(
                [
                    "--title", "Normalization probe",
                    "--body", "Probing target_wiki normalization.",
                    "--change-kind", "wiki-append",
                    "--target-wiki", variant,
                ],
                env={
                    "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                    "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
                },
            )
            if result.returncode != 0:
                raise AssertionError(f"{name}: " + (f"variant {variant!r}: CLI exited {result.returncode}: {result.stderr!r}"))
            yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
            if len(yaml_files) != 1:
                raise AssertionError(f"{name}: " + (f"variant {variant!r}: expected 1 YAML file; got {len(yaml_files)}"))
            yaml_path = os.path.join(outbox, yaml_files[0])
            try:
                parsed = _parse_yaml_file(yaml_path)
            except RuntimeError as exc:
                raise AssertionError(f"{name}: " + (f"variant {variant!r}: YAML parse error: {exc}"))
            got = parsed.get("target_wiki")
            if got != expected:
                raise AssertionError(f"{name}: " + (f"variant {variant!r}: expected target_wiki {expected!r}; got {got!r}"))


def test_doe_unresolvable_during_validation_exits_three() -> None:
    """Test 13 — DoE root unresolvable during --target-wiki validation → exit 3.

    Converted to the in-process pattern Test 14 below already uses, for the
    same reason and one more. `_force_doe_unresolvable_env()` was built when
    `MACHINE_LOCAL_IMPL` was the single lever over the registry rung; that rung
    now reads the registry IN-PROCESS (`machine_local_impl_resolve.
    registry_get()`, CLI spawn only as fallback), and the ladder beneath it has
    since grown five codename-free rungs (content-root pointer, marketplace
    cache, flat layout, CLAUDE_PLUGIN_ROOT, plugin-mirror live_path) that the
    helper never touched. On a real dev box those resolve, so the CLI reached
    the wiki-inventory check and exited 2 on a target-wiki miss — the test was
    asserting exit 3 against an environment that was never unresolvable.

    Neutralising the whole ladder by env is not the fix either: it is the SAME
    ladder `coordinator_registry`'s import-time manifest bootstrap rides, so a
    subprocess with every rung dead fails at import with an install-integrity
    error (exit 1) long before validation. There is no environment shape where
    "manifest bootstrap resolves" and "runtime content_root() does not" diverge.
    Patching `content_root` directly is what keeps the exit-3 branch and its
    remediation text covered.
    """
    import importlib.machinery
    import importlib.util as _importlib_util
    import io as _io
    import unittest.mock as _mock

    name = "Test 13 — DoE root unresolvable during --target-wiki validation → exit 3, nothing written"
    cli_path = _script_path()
    loader = importlib.machinery.SourceFileLoader("coordinator_lesson_promote_t13", cli_path)
    spec = _importlib_util.spec_from_loader("coordinator_lesson_promote_t13", loader)
    cli_mod = _importlib_util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(cli_mod)

    captured_err = _io.StringIO()
    captured_out = _io.StringIO()
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        with (
            _mock.patch.dict(os.environ, {"LESSON_PROMOTE_OUTBOX_ROOT": outbox}),
            _mock.patch.object(
                cli_mod, "content_root",
                side_effect=cli_mod._DoeUnresolvable(
                    "repos.content_root not set in machine-local registry and "
                    "REPO_CONTENT_ROOT env var not set"
                ),
            ),
            _mock.patch.object(
                cli_mod, "_describe_schema_node",
                return_value={"enums": {"change_kind": ["doctrine-edit", "wiki-append", "skill-edit"]}},
            ),
            _mock.patch("sys.stderr", captured_err),
            _mock.patch("sys.stdout", captured_out),
        ):
            rc = cli_mod.main([
                "--title", "some title",
                "--body", "some body",
                "--change-kind", "wiki-append",
                "--target-wiki", "docs/wiki/some-real-target.md",
            ])

        if rc != 3:
            raise AssertionError(f"{name}: " + (f"expected exit 3; got {rc}. stderr: {captured_err.getvalue()!r}"))
        if "machine-local set repos.content_root" not in captured_err.getvalue():
            raise AssertionError(f"{name}: " + (f"stderr missing remediation text: {captured_err.getvalue()!r}"))
        if os.path.isdir(outbox) and os.listdir(outbox):
            raise AssertionError(f"{name}: " + ("outbox has entries but the write should have been skipped"))


def test_doe_unresolvable_at_write_time_exits_three() -> None:
    """Test 14 — DoE root unresolvable at write time (validation bypassed via 'unknown') → exit 3.

    Rewired (de-node cutover, 480ad8f8 / W0.5 Option B+C, 2026-07-19): this test used
    to force a totally seam-absent AGENT_KLABAUTER_ROOT (`_force_legacy_route_env`) to route the
    OUTER queue.promote op to legacy_fn(), while `_force_doe_unresolvable_env()` made
    legacy_fn()'s own content_root() call raise `_DoeUnresolvable` — pinning the CLI's
    distinctive "machine-local set repos.content_root" remediation text, which only the
    legacy_fn() handler prints (the native op's {skipped:true} path returns a
    different, shorter reason string with no remediation line — see
    coordinator_core/ops/queue_promote.py's `_DoeUnresolvable` handler).
    That combination is no longer reachable via subprocess: main() calls
    `_describe_schema_node("lessons-outbox")` UNCONDITIONALLY before the routing gate,
    and that call routes through the SAME AGENT_KLABAUTER_ROOT-keyed seam check as the outer
    queue.promote op — with schema ops having no legacy fallback post-cutover, a truly
    seam-absent AGENT_KLABAUTER_ROOT now fails at the schema step, before legacy_fn is ever
    reached (empirically confirmed: exit 1, "schema load failed", not exit 3). There is
    no environment shape where "schema seam present" and "queue.promote seam absent"
    diverge, since both resolve the same AGENT_KLABAUTER_ROOT. Converted to load the CLI as a
    module and mock `_cc_route`/`_write_entry` directly (the same in-process pattern
    already used by coordinator/bin/tests/test_lesson_promote.py's AC6 routing-branch
    tests) so legacy_fn()'s own `_DoeUnresolvable` handler — and its remediation text —
    stays covered independent of native-seam plumbing.
    """
    import importlib.machinery
    import importlib.util as _importlib_util
    import io as _io
    import unittest.mock as _mock

    name = "Test 14 — DoE root unresolvable at write time (validation bypassed via 'unknown') → exit 3"
    cli_path = _script_path()
    loader = importlib.machinery.SourceFileLoader("coordinator_lesson_promote_t14", cli_path)
    spec = _importlib_util.spec_from_loader("coordinator_lesson_promote_t14", loader)
    cli_mod = _importlib_util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(cli_mod)

    def _fake_route(op, params, repo_root, legacy_fn):
        return legacy_fn()

    captured_err = _io.StringIO()
    captured_out = _io.StringIO()
    with (
        _mock.patch.object(cli_mod, "_cc_route", side_effect=_fake_route),
        _mock.patch.object(
            cli_mod, "_describe_schema_node",
            return_value={"enums": {"change_kind": ["doctrine-edit", "wiki-append", "skill-edit"]}},
        ),
        _mock.patch.object(cli_mod, "_resolve_from_repo", return_value="coordinator-content-repo"),
        _mock.patch.object(cli_mod, "_current_repo_root", return_value="/fake/repo"),
        _mock.patch.object(
            cli_mod, "_write_entry",
            side_effect=cli_mod._DoeUnresolvable(
                "repos.content_root not set in machine-local registry and REPO_CONTENT_ROOT env var not set"
            ),
        ),
        _mock.patch("sys.stderr", captured_err),
        _mock.patch("sys.stdout", captured_out),
    ):
        rc = cli_mod.main([
            "--title", "some title",
            "--body", "some body",
            "--change-kind", "doctrine-edit",
            "--target-wiki", "unknown",
        ])

    if rc != 3:
        raise AssertionError(f"{name}: " + (f"expected exit 3; got {rc}. stderr: {captured_err.getvalue()!r}"))
    if "Lesson outbox entry written" in captured_out.getvalue():
        raise AssertionError(f"{name}: " + (f"stdout claims a write happened despite unresolvable DoE root: {captured_out.getvalue()!r}"))
    if "machine-local set repos.content_root" not in captured_err.getvalue():
        raise AssertionError(f"{name}: " + (f"stderr missing remediation text: {captured_err.getvalue()!r}"))


def test_native_route_carries_the_validated_content_root() -> None:
    """claude-klabauter#33 — the native queue.promote op must write under the DoE
    root the CLI resolved, the same one --target-wiki was
    validated against, so the CLI hands it over as the `content_root` param."""
    import importlib.machinery
    import importlib.util as _importlib_util
    import io as _io
    import unittest.mock as _mock

    cli_path = _script_path()
    loader = importlib.machinery.SourceFileLoader("coordinator_lesson_promote_doe_param", cli_path)
    spec = _importlib_util.spec_from_loader("coordinator_lesson_promote_doe_param", loader)
    cli_mod = _importlib_util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(cli_mod)

    seen: dict = {}

    def _fake_route(op, params, repo_root, legacy_fn):
        seen.update(params)
        return {"out_path": "/doe/from/env/state/lessons-outbox/x.yaml"}

    with (
        _mock.patch.object(cli_mod, "_cc_route", side_effect=_fake_route),
        _mock.patch.object(
            cli_mod, "_describe_schema_node",
            return_value={"enums": {"change_kind": ["doctrine-edit", "wiki-append", "skill-edit"]}},
        ),
        _mock.patch.object(cli_mod, "_resolve_from_repo", return_value="coordinator-content-repo"),
        _mock.patch.object(cli_mod, "_current_repo_root", return_value="/fake/repo"),
        _mock.patch.object(cli_mod, "content_root", return_value="/doe/from/env", create=True),
        _mock.patch.dict(os.environ, {}, clear=False) as env,
        _mock.patch("sys.stdout", _io.StringIO()),
    ):
        env.pop("LESSON_PROMOTE_OUTBOX_ROOT", None)
        env.pop("REPO_CONTENT_ROOT", None)
        rc = cli_mod.main([
            "--title", "some title",
            "--body", "some body",
            "--change-kind", "doctrine-edit",
            "--target-wiki", "unknown",
        ])

    assert rc == 0
    assert seen.get("content_root") == "/doe/from/env"


def test_skill_edit_target_wiki_bypasses_wiki_normalization() -> None:
    name = (
        "Test 15 — skill-edit + SKILL.md --target-wiki round-trips byte-identically, "
        "no docs/wiki/ collapse, no inventory validation, exit 0"
    )
    target = "coordinator/skills/pickup/SKILL.md"
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "unrelated.md")
        result = _run_cli(
            [
                "--title", "Skill edit lesson promotion",
                "--body", "Adding a missing step to the pickup skill.",
                "--change-kind", "skill-edit",
                "--target-wiki", target,
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"CLI exited {result.returncode}: {result.stderr!r}"))
        yaml_files = [f for f in os.listdir(outbox) if f.endswith(".yaml")]
        if len(yaml_files) != 1:
            raise AssertionError(f"{name}: " + (f"expected exactly 1 YAML file; found {len(yaml_files)}: {yaml_files}"))
        yaml_path = os.path.join(outbox, yaml_files[0])
        try:
            parsed = _parse_yaml_file(yaml_path)
        except RuntimeError as exc:
            raise AssertionError(f"{name}: " + (f"YAML parse error: {exc}"))
        got = parsed.get("target_wiki")
        if got != target:
            raise AssertionError(f"{name}: " + (f"expected target_wiki to round-trip UNCHANGED as {target!r}; got {got!r} "
                "(a docs/wiki/-prefixed value here means the change_kind gate regressed)"))


def test_wiki_append_bogus_target_still_validates() -> None:
    name = (
        "Test 16 — wiki-append + bogus --target-wiki → exit 2, closest-match "
        "suggestions still offered (wiki-targeting kinds keep full validation)"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "close-match.md", "another-wiki.md")
        result = _run_cli(
            [
                "--title", "some title",
                "--body", "some body",
                "--change-kind", "wiki-append",
                "--target-wiki", "clos-match",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
    if result.returncode != 2:
        raise AssertionError(f"{name}: " + (f"expected exit 2; got {result.returncode}. stderr: {result.stderr!r}"))
    if "close-match.md" not in result.stderr:
        raise AssertionError(f"{name}: " + (f"stderr does not offer the closest match 'close-match.md': {result.stderr!r}"))
    if os.path.isdir(outbox) and os.listdir(outbox):
        raise AssertionError(f"{name}: " + ("outbox has entries but validation should have rejected before any write"))


def test_allow_new_wiki_rejected_for_non_wiki_change_kind() -> None:
    name = (
        "Test 17 — --change-kind doctrine-edit --allow-new-wiki → exit 2 at argparse "
        "time (mismatch rejected before the inventory check runs)"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        outbox = os.path.join(tmpdir, "state", "lessons-outbox")
        wiki_root = _wiki_root_with(tmpdir, "unrelated.md")
        result = _run_cli(
            [
                "--title", "some title",
                "--body", "some body",
                "--change-kind", "doctrine-edit",
                "--target-wiki", "nonexistent.md",
                "--allow-new-wiki",
            ],
            env={
                "LESSON_PROMOTE_OUTBOX_ROOT": outbox,
                "LESSON_PROMOTE_WIKI_ROOT": wiki_root,
            },
        )
    if result.returncode != 2:
        raise AssertionError(f"{name}: " + (f"expected exit 2; got {result.returncode}. stderr: {result.stderr!r}"))
    if "wiki-new" not in result.stderr:
        raise AssertionError(f"{name}: " + (f"stderr does not name the wiki-new requirement: {result.stderr!r}"))
    if os.path.isdir(outbox) and os.listdir(outbox):
        raise AssertionError(f"{name}: " + ("outbox has entries but the mismatch should have been rejected before any write"))

