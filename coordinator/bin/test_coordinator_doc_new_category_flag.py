
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


_TYPES_AND_DEFAULT_CATEGORY: dict[str, str] = {
    "handoff": "infra",
    "recovery": "infra",
    "spinoff": "infra",
    "roadmap-baton": "roadmap",
    "goal-seed": "infra",
    "roadmap-seed": "roadmap",
}

_REQUIRED_ARGS: dict[str, list[str]] = {
    "roadmap-baton": [
        "--roadmap-id", "smoke-rm", "--stub-id", "smoke-rm-1", "--no-sizing-object",
    ],
}


def _repo_bin_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def _cli_path() -> str:
    return os.path.join(_repo_bin_dir(), "coordinator-doc-new.py")


def _invoke(doc_type: str, out_path: str, extra_args: list[str]) -> tuple[int, str]:
    cmd = [
        sys.executable,
        _cli_path(),
        "--type",
        doc_type,
        "--title",
        "smoke",
        "--out",
        out_path,
        *_REQUIRED_ARGS.get(doc_type, []),
        *extra_args,
    ]
    # The spinoff scaffolder refuses fail-loud when no session id resolves
    # (COORDINATOR_SESSION_ID > CLAUDE_SESSION_ID > CLAUDE_CODE_SESSION_ID all
    # unset), so an ambient-env-dependent child would pass under an interactive
    # session and fail wherever the fleet runs this suite without one. Pin the
    # highest-precedence rung to a literal so the category assertions below
    # exercise category handling and never the session-resolution arm.
    #
    # Negative-spec: does NOT assert anything about the resolved session id --
    # that property is owned by
    # tests/test_coordinator_doc_new_spinoff_resolvable_fields.py.
    env = {**os.environ, "COORDINATOR_SESSION_ID": "test-category-flag-session"}
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        **no_console_creationflags(),
    )
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def test_default_category_unchanged_when_flag_omitted() -> None:
    with tempfile.TemporaryDirectory(prefix="coordinator-doc-new-category-flag-") as tmpdir:
        for doc_type, expected_default in _TYPES_AND_DEFAULT_CATEGORY.items():
            name = f"--type {doc_type} (no --category): defaults to category: {expected_default}"
            out_path = os.path.join(tmpdir, f"{doc_type}-default.md")
            try:
                rc, combined = _invoke(doc_type, out_path, [])
            except subprocess.TimeoutExpired:
                raise AssertionError(f"{name}: " + ("scaffold invocation timed out after 60s"))
            if rc != 0:
                raise AssertionError(f"{name}: " + (f"exited {rc}, expected 0. Output: {combined.strip()[:500]}"))
            if not os.path.isfile(out_path):
                raise AssertionError(f"{name}: " + (f"scaffold exited 0 but {out_path} was not written"))
            with open(out_path, "r", encoding="utf-8") as f:
                body = f.read()
            if f"category: {expected_default}" not in body:
                raise AssertionError(f"{name}: " + (f"expected literal 'category: {expected_default}' in output; not found. "
                    f"Output head: {body[:300]!r}"))


def test_explicit_category_flag_is_honored() -> None:
    with tempfile.TemporaryDirectory(prefix="coordinator-doc-new-category-flag-") as tmpdir:
        for doc_type in _TYPES_AND_DEFAULT_CATEGORY:
            name = f"--type {doc_type} --category docs: emits category: docs"
            out_path = os.path.join(tmpdir, f"{doc_type}-explicit.md")
            try:
                rc, combined = _invoke(doc_type, out_path, ["--category", "docs"])
            except subprocess.TimeoutExpired:
                raise AssertionError(f"{name}: " + ("scaffold invocation timed out after 60s"))
            if rc != 0:
                raise AssertionError(f"{name}: " + (f"exited {rc}, expected 0. Output: {combined.strip()[:500]}"))
            with open(out_path, "r", encoding="utf-8") as f:
                body = f.read()
            if "category: docs" not in body:
                raise AssertionError(f"{name}: " + (f"expected literal 'category: docs' in output; not found. "
                    f"Output head: {body[:300]!r}"))


def test_unknown_category_fails_loud_naming_legal_values() -> None:
    legal_values = ("roadmap", "infra", "bug", "docs", "research", "refactor",
                     "uncategorized", "queue-derived-baton")
    with tempfile.TemporaryDirectory(prefix="coordinator-doc-new-category-flag-") as tmpdir:
        for doc_type in _TYPES_AND_DEFAULT_CATEGORY:
            name = f"--type {doc_type} --category feature: fails loud, names legal values"
            out_path = os.path.join(tmpdir, f"{doc_type}-bad.md")
            try:
                rc, combined = _invoke(doc_type, out_path, ["--category", "feature"])
            except subprocess.TimeoutExpired:
                raise AssertionError(f"{name}: " + ("scaffold invocation timed out after 60s"))
            if rc == 0:
                raise AssertionError(f"{name}: " + ("exited 0 for an out-of-enum --category value; expected nonzero"))
            if os.path.isfile(out_path):
                raise AssertionError(f"{name}: " + (f"{out_path} was written despite an invalid --category — must fail before write"))
            missing = [v for v in legal_values if v not in combined]
            if missing:
                raise AssertionError(f"{name}: " + (f"error output does not name all legal values; missing: {missing}. "
                    f"Output: {combined.strip()[:500]}"))


def test_spinoff_workstream_resolves_through_the_cli() -> None:
    """The `workstream` half of the placeholder gate below only ever exercises
    the omit-path: its pinned `COORDINATOR_SESSION_ID` holds no baton, so
    `_resolve_spinoff_origin` returns a `workstream` of `None` on every run and the "no
    PLACEHOLDER" assertion is satisfied by absence, never by a real resolved
    value surviving the CLI subprocess round-trip (code-review finding,
    2026-08-21: `test_spinoff_resolvable_fields_never_scaffold_as_placeholder`
    can pass vacuously for `workstream`).

    This test closes that gap: seeds a real git repo with a
    `state/handoffs/held.md` baton whose `claimed_by` mirror field matches the
    invoked session id and carries a known `workstream:`, invokes the CLI with
    that repo as cwd, and asserts the EMITTED bytes on disk carry the seeded
    value verbatim -- proving the resolve arm, not just the omit arm, survives
    the subprocess boundary. `_resolve_origin_handoff`'s mirror fallback (no
    ledger claim dir exists in a fresh `git init`) is exercised for real, not
    mocked -- the same seam `ResolveSpinoffWorkstreamTest` in
    `tests/test_coordinator_doc_new_spinoff_resolvable_fields.py` only ever
    mocks at the point of use.
    """
    with tempfile.TemporaryDirectory(prefix="coordinator-doc-new-spinoff-workstream-cli-") as tmp_repo:
        init = git_setup.run(
            ["git", "init", "-q", tmp_repo],
            capture_output=True,
            text=True,
            timeout=30,
            **no_console_creationflags(),
        )
        if init.returncode != 0:
            raise AssertionError(f"git init failed for CLI-round-trip fixture repo: {init.stderr}")
        handoffs_dir = os.path.join(tmp_repo, "state", "handoffs")
        os.makedirs(handoffs_dir)
        session_id = "cli-workstream-round-trip-session"
        seeded_workstream = "cli-round-trip-workstream-slug"
        with open(os.path.join(handoffs_dir, "held.md"), "w", encoding="utf-8") as f:
            f.write(
                "---\n"
                "title: held\n"
                f"claimed_by: {session_id}\n"
                f"workstream: {seeded_workstream}\n"
                "---\n"
                "body\n"
            )
        out_path = os.path.join(tmp_repo, "spinoff-workstream-cli.md")
        cmd = [
            sys.executable,
            _cli_path(),
            "--type", "spinoff",
            "--title", "smoke",
            "--out", out_path,
        ]
        env = {**os.environ, "COORDINATOR_SESSION_ID": session_id}
        try:
            result = subprocess.run(
                cmd,
                cwd=tmp_repo,
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                **no_console_creationflags(),
            )
        except subprocess.TimeoutExpired:
            raise AssertionError("spinoff scaffold invocation timed out after 60s")
        combined = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            raise AssertionError(f"spinoff scaffold exited {result.returncode}, expected 0. Output: {combined.strip()[:500]}")
        if not os.path.isfile(out_path):
            raise AssertionError(f"spinoff scaffold exited 0 but {out_path} was not written")
        with open(out_path, "r", encoding="utf-8") as f:
            body = f.read()
        expected_line = f'workstream: "{seeded_workstream}"'
        if expected_line not in body:
            raise AssertionError(
                f"spinoff scaffolded through the CLI against a repo with a claimed baton "
                f"carrying workstream: {seeded_workstream!r} did not emit {expected_line!r} -- "
                f"the resolve arm did not survive the CLI subprocess round-trip. "
                f"Output head: {body[:400]!r}"
            )


def test_spinoff_resolvable_fields_never_scaffold_as_placeholder() -> None:
    """Standing gate: a spinoff scaffolded THROUGH THE CLI never emits
    `PLACEHOLDER` in a field the engine can resolve.

    This property already shipped once (2026-08-20) and silently stopped
    working: a stale-buffer full-file commit reverted it 33 seconds later, the
    scaffolder went back to emitting `authoring_session: PLACEHOLDER`, and the
    publish pipeline faithfully mirrored the reverted file. Nothing was red for
    a full day; the EM hand-edited the field after every spinoff instead.

    Asserted through the subprocess surface deliberately. The in-process
    sibling gate
    (`tests/test_coordinator_doc_new_spinoff_resolvable_fields.py`) covers the
    emitter's own branching, but an in-process green is exactly the signal that
    hid the original incident -- only spawning the CLI proves the bytes on disk
    still resolve the field.

    Negative-spec: asserts only that these fields are ABSENT-or-real, never
    which session id or workstream resolves -- the values are environment-
    dependent by construction, and pinning them would make this gate a
    fixture-parity test rather than a placeholder gate. This session holds no
    baton, so `workstream` is satisfied here by absence on every run -- the
    resolve arm surviving the CLI subprocess round-trip is proven separately by
    `test_spinoff_workstream_resolves_through_the_cli` above, not by this test.
    A `PLACEHOLDER` value is never a pass, for either field.
    """
    with tempfile.TemporaryDirectory(prefix="coordinator-doc-new-spinoff-gate-") as tmpdir:
        out_path = os.path.join(tmpdir, "spinoff-resolvable-fields.md")
        try:
            rc, combined = _invoke("spinoff", out_path, [])
        except subprocess.TimeoutExpired:
            raise AssertionError("spinoff scaffold invocation timed out after 60s")
        if rc != 0:
            raise AssertionError(f"spinoff scaffold exited {rc}, expected 0. Output: {combined.strip()[:500]}")
        if not os.path.isfile(out_path):
            raise AssertionError(f"spinoff scaffold exited 0 but {out_path} was not written")
        with open(out_path, "r", encoding="utf-8") as f:
            body = f.read()
        for field in ("authoring_session", "workstream"):
            offenders = [
                line for line in body.splitlines()
                if line.startswith(f"{field}:") and "PLACEHOLDER" in line
            ]
            if offenders:
                raise AssertionError(
                    f"spinoff scaffolded through the CLI emitted a placeholder in the "
                    f"engine-resolvable field {field!r}: {offenders[0]!r}. The engine "
                    f"knows this value; a scaffold must never hand it back to the EM to "
                    f"type in. Output head: {body[:300]!r}"
                )
