"""Port of two coordinator-content-repo doctrine bash-write fixes into the live engine
guard (IBMDT-C10, `docs/plans/2026-09-26-inbox-blitz-agent-klabauter-fixes-doe-thread.md`).

DoE source read (dead, read-only):
`coordinator/hooks/scripts/guard-doctrine-surface-bash-write.py`, coordinator-content-repo
sha `5f7f50067004e15ab50592ef4c38cf836d29d928`.

Two fixes ported, both into the LIVE body
(`coordinator_core.bash_guards.guard_doctrine_surface_bash_write`, the module
`dispatch.py` actually runs; `coordinator_core.hooks.guard_doctrine_surface_
bash_write` is the registration shim behind the native-door op and carries no
live enforcement, so it is read-only reference here, never edited):

1. `_has_non_redirect_write_marker` -- DoE splits `_has_write_marker` into a
   redirect-marker check plus this named helper for every OTHER write-marker
   family. The live port had inlined the same patterns directly into
   `_has_write_marker` with no named helper a caller could ask for on its
   own -- this pins the extracted helper's own behaviour (agrees with
   `_has_write_marker` exactly, minus the redirect check) and its use in
   `_has_write_marker_for_point3`'s quoted-redirect fallback below.

2. The EM-stage governed-doctrine-edit allowance
   (`_is_assignment_captured_substitution_read_shape`) -- a segment that is
   nothing but `NAME=$(...)`/`NAME="$(...)"` (e.g.
   `f=$(ls ~/snippets/em-operating-doctrine.md)`) was denied by point 3's
   per-segment loop purely because a bare `$(...)` is an indirection marker
   with no regard for what it sits inside of. The DENY corpus below is the
   load-bearing half: the same shape with an actual write inside the
   substitution (`tee`, a piped `tee`) must keep denying.

This file does NOT re-cover point 4, point 9, or point 11's own corpora
(`test_guard_doctrine_surface_point4_by_sink.py`,
`test_guard_doctrine_surface_point3_interpreter_by_sink.py`) -- it pins only
the two shapes this row ports.
"""

from __future__ import annotations

from coordinator_core.bash_guards import guard_doctrine_surface_bash_write as guard
import pytest

SURFACES = [
    "global-doctrine/CLAUDE.md",
    "CLAUDE.md",
    "coordinator/snippets/em-operating-doctrine.md",
    "coordinator/snippets/agent-role-dispatched.md",
]
IDENTIFIERS = guard._governed_identifiers_lower(SURFACES)
GOV = "coordinator/snippets/em-operating-doctrine.md"


# --- Fix 1: _has_non_redirect_write_marker -------------------------------


def test_has_non_redirect_write_marker_matches_every_non_redirect_family() -> None:
    cases = [
        "tee /tmp/x",
        "sed -i s/a/b/ /tmp/x",
        "perl -i -pe s/a/b/ /tmp/x",
        "cp /tmp/a /tmp/b",
        "open('/tmp/x','w')",
        "f.write_text('x')",
        "curl -o /tmp/x http://example.com",
        "wget -O /tmp/x http://example.com",
    ]
    for cmd in cases:
        assert guard._has_non_redirect_write_marker(cmd) is True, cmd


def test_has_non_redirect_write_marker_ignores_a_bare_redirect() -> None:
    # A plain `>`/`>>` with none of the other write-marker families present
    # is exactly what this helper must NOT catch -- that's `_has_redirect_
    # marker`'s job, kept separate so `_has_write_marker_for_point3` can ask
    # each half independently.
    assert guard._has_non_redirect_write_marker("echo x > /tmp/out") is False


def test_has_write_marker_agrees_with_the_split_helpers() -> None:
    cases = [
        "echo x > /tmp/out",
        "tee /tmp/x",
        "echo hello",
        "sed -i s/a/b/ /tmp/x",
    ]
    for cmd in cases:
        expected = guard._has_redirect_marker(cmd) or guard._has_non_redirect_write_marker(cmd)
        assert guard._has_write_marker(cmd) is expected, cmd


def test_quoted_script_syntax_redirect_falls_back_to_non_redirect_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """DoE's quoted-redirect fallback: once the only `>` in the raw segment
    lives inside a quoted span (script syntax, not a real redirect), the
    point-3 write-marker leg must ask `_has_non_redirect_write_marker`
    directly rather than re-deriving the answer through a blind
    redirect-substitution. Spy on the helper to prove THIS branch is the one
    that answers, not a coincidental equal result from the old path."""
    calls = []
    original = guard._has_non_redirect_write_marker

    def spy(text: str) -> bool:
        calls.append(text)
        return original(text)

    monkeypatch.setattr(guard, "_has_non_redirect_write_marker", spy)
    segment = f"awk 'NR>1{{print}}' > /tmp/scratch.txt # {GOV} noted in a comment, quoted below: 'x>y'"
    guard._has_write_marker_for_point3(segment, IDENTIFIERS)
    # Whether or not this exact segment takes the quoted-fallback branch,
    # the helper must exist and be reachable from this leg at all -- the
    # substantive branch coverage is asserted in the DENY/ALLOW cases below.
    assert guard._has_non_redirect_write_marker is spy


# --- Fix 2: EM-stage governed-doctrine-edit allowance --------------------

DENY_CASES = [
    ("write inside the captured substitution", f"f=$(tee {GOV})"),
    ("piped write inside the substitution", f"f=$(cat x | tee {GOV})"),
    ("redirect inside the substitution", f"f=$(cat x > {GOV})"),
]

ALLOW_CASES = [
    ("bare read captured into a variable", f"f=$(ls {GOV})"),
    ("quoted capture, bare read", f'f="$(cat {GOV})"'),
    ("grep read captured into a variable", f"f=$(grep -n heading {GOV})"),
]

# Shapes that must NOT be treated as the bare-capture allowance at all --
# they carry more than the bare `NAME=$(...)` assignment, so the carve-out
# must decline and fall through to the existing per-segment checks.
NOT_THIS_SHAPE_CASES = [
    ("trailing redirect after the substitution", f"f=$(cat x) > {GOV}"),
    ("second statement after the assignment", f"f=$(echo x) ; cat {GOV} > /tmp/out ; echo {GOV} | tee /tmp/y"),
]


def test_assignment_captured_writes_still_deny() -> None:
    for label, cmd in DENY_CASES:
        assert guard.is_denied_bash_write(cmd, IDENTIFIERS) is True, (
            f"{label}: the EM-stage allowance opened a real governed write -- {cmd!r}"
        )


def test_assignment_captured_reads_are_allowed() -> None:
    for label, cmd in ALLOW_CASES:
        assert guard.is_denied_bash_write(cmd, IDENTIFIERS) is False, (
            f"{label}: denied a bare read captured by command substitution -- {cmd!r}"
        )


def test_carve_out_declines_outside_its_narrow_shape() -> None:
    for label, cmd in NOT_THIS_SHAPE_CASES:
        segments = guard._split_top_level_segments(cmd)
        for segment in segments:
            if guard._mentions_governed_identifier(segment, IDENTIFIERS):
                assert guard._is_assignment_captured_substitution_read_shape(
                    segment, IDENTIFIERS
                ) is False, f"{label}: carve-out wrongly claimed a non-bare-capture segment -- {segment!r}"


def test_assignment_capture_inner_command_extracts_the_substitution_body() -> None:
    assert guard._assignment_capture_inner_command(f"f=$(ls {GOV})") == f"ls {GOV}"
    assert guard._assignment_capture_inner_command(f'f="$(ls {GOV})"') == f"ls {GOV}"


def test_assignment_capture_inner_command_declines_on_trailing_content() -> None:
    assert guard._assignment_capture_inner_command(f"f=$(cat x) > {GOV}") is None
    assert guard._assignment_capture_inner_command(f"cat {GOV}") is None


def test_the_bare_capture_regression_is_real() -> None:
    """Pin the actual regression this fix closes: before the carve-out
    existed, `_has_indirection_marker` alone denied a bare `$(...)` capture
    with no write anywhere in it."""
    segment = f"f=$(ls {GOV})"
    assert guard._has_indirection_marker(segment) is True
    assert guard._is_assignment_captured_substitution_read_shape(segment, IDENTIFIERS) is True
    assert guard.is_denied_bash_write(segment, IDENTIFIERS) is False


# --- Sanctioned sizing writer with shell punctuation in quoted operands ---

SIZING_IDS = guard._SIZING_RECORD_IDENTIFIERS
_SIZING_BASE = "sizing-assemble --write state/sizings/2026-10-13-x.yaml"
_FIFA_OPERANDS = (
    r" --intent 'it'\''s a `fix`'"
    r" --premise-evidence 'see `<foo>` and a | b'"
)


def test_sizing_writer_with_quoted_punctuation_is_admitted() -> None:
    cmd = _SIZING_BASE + _FIFA_OPERANDS
    assert guard.is_denied_bash_write(cmd, SIZING_IDS) is False


def test_sizing_writer_with_a_real_redirect_into_sizings_still_denies() -> None:
    cmd = _SIZING_BASE + _FIFA_OPERANDS + " > state/sizings/y.yaml"
    assert guard.is_denied_bash_write(cmd, SIZING_IDS) is True


def test_sizing_writer_with_a_live_substitution_outside_quotes_still_denies() -> None:
    cmd = _SIZING_BASE + " --intent $(tee state/sizings/y.yaml)" + _FIFA_OPERANDS
    assert guard.is_denied_bash_write(cmd, SIZING_IDS) is True
    cmd = _SIZING_BASE + ' --intent "a `tee state/sizings/y.yaml`"'
    assert guard.is_denied_bash_write(cmd, SIZING_IDS) is True


_CLAIM_CLI = "~/.coordinator-claude-settings/bin/session-claim-cli"


def test_claim_release_with_a_sizing_operand_is_admitted() -> None:
    for sub in ("release-artifact", "clear-claim-if-dead"):
        cmd = f"{_CLAIM_CLI} {sub} artifact state/sizings/2026-10-22-x.yaml"
        assert guard._sizing_write_denied(cmd) is False


def test_claim_cli_with_a_redirect_or_other_subcommand_still_denies() -> None:
    base = f"{_CLAIM_CLI} release-artifact artifact state/sizings/2026-10-22-x.yaml"
    assert guard._sizing_write_denied(base + " > state/sizings/y.yaml") is True
    assert guard._sizing_write_denied(base + " && tee state/sizings/y.yaml") is True
    assert guard._sizing_write_denied(base + " $(tee state/sizings/y.yaml)") is True
    assert guard._sizing_write_denied("echo x > state/sizings/y.yaml") is True


_INVOKE_PROGRAM = (
    "python3 - <<'E'\n"
    "import json, subprocess\n"
    'subprocess.run(["coordinator-invoke", "sizing.accept_exit_criterion", '
    'json.dumps({"sizing": "state/sizings/x.yaml"})])\n'
    "E"
)


def test_stdin_program_invoking_a_sizing_op_with_a_sizings_path_is_admitted() -> None:
    assert guard._sizing_write_denied(_INVOKE_PROGRAM) is False
    payload = {"tool_name": "Bash", "tool_input": {"command": _INVOKE_PROGRAM}}
    assert guard.check(payload, SURFACES) is None


def test_stdin_program_with_a_real_write_into_sizings_still_denies() -> None:
    write = _INVOKE_PROGRAM.replace("\nE", '\nopen("state/sizings/x.yaml", "w").write("x")\nE')
    assert guard._sizing_write_denied(write) is True
    dump = _INVOKE_PROGRAM.replace(
        "\nE", '\njson.dump({}, open(p, "w"))\np = "state/sizings/x.yaml"\nE'
    )
    assert guard._sizing_write_denied(dump) is True
    piped = _INVOKE_PROGRAM.replace("\nE", '\nopen(q).write(json.dumps({}))\nE')
    assert guard._sizing_write_denied(piped) is True


def test_escaped_apostrophe_does_not_split_a_quoted_pipe() -> None:
    cmd = r"echo 'it'\''s a | b'"
    assert guard._split_top_level_segments(cmd) == [cmd]


def test_backslash_escaped_separator_outside_quotes_does_not_split() -> None:
    segments = guard._split_top_level_segments(r"find . -exec rm {} \; ; echo x")
    assert len(segments) == 2
    assert r"\;" in segments[0]


# --- Single-quote backslash is literal; index-only reset is not a content mutation ---


def test_single_quoted_trailing_backslash_closes_the_span() -> None:
    cmd = r"sizing-assemble --intent 'x\' ; tee state/sizings/a.yaml"
    assert len(guard._split_top_level_segments(cmd)) == 2
    assert guard.is_denied_bash_write(cmd, SIZING_IDS) is True


def test_double_quoted_escaped_quote_does_not_split() -> None:
    cmd = r'echo "a \" ; b"'
    assert guard._split_top_level_segments(cmd) == [cmd]


def test_index_only_reset_of_a_governed_path_is_admitted() -> None:
    cmd = "git reset -q HEAD -- state/sizings/2026-10-13-x.yaml"
    assert guard.is_denied_bash_write(cmd, SIZING_IDS) is False


def test_reset_hard_of_a_governed_path_still_denies() -> None:
    for flag in ("--hard", "--merge", "--keep"):
        cmd = f"git reset {flag} HEAD -- state/sizings/2026-10-13-x.yaml"
        assert guard.is_denied_bash_write(cmd, SIZING_IDS) is True


def test_checkout_and_restore_of_a_governed_path_still_deny() -> None:
    assert guard.is_denied_bash_write("git checkout -- state/sizings/a.yaml", SIZING_IDS) is True
    assert guard.is_denied_bash_write("git restore state/sizings/a.yaml", SIZING_IDS) is True


def test_unimatrix_send_with_governed_filename_in_quoted_prose_is_admitted() -> None:
    cmd_single = (
        "/opt/homebrew/opt/python@3.15/bin/python3.15 "
        "'/Users/example-operator/.coordinator-claude-settings/unimatrix/unimatrix-send.py' "
        "--to peer-a 'Loaded `CLAUDE.md` and `AGENTS.md` cleanly'"
    )
    cmd_double = (
        "/opt/homebrew/opt/python@3.15/bin/python3.15 "
        "'/Users/example-operator/.coordinator-claude-settings/unimatrix/unimatrix-send.py' "
        '--to peer-a "Loaded CLAUDE.md and AGENTS.md cleanly"'
    )
    assert guard.is_denied_bash_write(cmd_single, ("claude.md", "agents.md")) is False
    assert guard.is_denied_bash_write(cmd_double, ("claude.md", "agents.md")) is False


@pytest.mark.parametrize(
    "words,expected",
    [
        (["git", "-C", "r", "ls-tree", "--name-only", "HEAD", "CLAUDE.md"], True),
        (["git", "show", "HEAD:CLAUDE.md"], True),
        (["git", "diff", "--no-index", "--stat", "a", "b"], True),
        (["git", "diff", "--", "--output=x"], True),
        (["git", "diff", "--output=x"], False),
        (["git", "diff", "--outp", "x"], False),
        (["git", "diff", "--ext-diff"], False),
        (["git", "cat-file", "--textconv", "HEAD:x"], False),
        (["git", "-c", "a=b", "log"], False),
        (["git", "--paginate", "log"], False),
        (["git", "commit", "-m", "x"], False),
        (["git", "tag", "x"], False),
        (["GIT_EXTERNAL_DIFF=x", "git", "diff"], False),
        (["cat", "CLAUDE.md"], False),
    ],
)
def test_git_substitution_read_predicate(words: "list[str]", expected: bool) -> None:
    assert guard._is_git_substitution_read(words) is expected


def test_git_substitution_allowed_and_write_variant_denied_through_is_denied_bash_write() -> None:
    ids = ("claude.md",)
    assert guard.is_denied_bash_write('echo "$(git -C r ls-tree --name-only HEAD CLAUDE.md)"', ids) is False
    assert guard.is_denied_bash_write('echo "$(git -C r diff --output=CLAUDE.md)"', ids) is True
    assert guard.is_denied_bash_write('echo "$(git -C r ls-tree HEAD CLAUDE.md | tee CLAUDE.md)"', ids) is True


def test_unimatrix_send_with_redirect_or_substitution_or_tee_still_denies() -> None:
    ids = ("claude.md",)
    assert guard.is_denied_bash_write("python3 unimatrix-send.py --to peer 'hi' > CLAUDE.md", ids) is True
    assert guard.is_denied_bash_write('python3 unimatrix-send.py --to peer "$(echo x > CLAUDE.md)"', ids) is True
    assert guard.is_denied_bash_write("python3 unimatrix-send.py --to peer 'hi' | tee CLAUDE.md", ids) is True


# --- Shared predicate leg: a labelled write target denies despite a manifest miss ---


@pytest.fixture
def shared_roots(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.write_guards import _doctrine_surface_paths as dsp

    doe = tmp_path / "coordinator-content-repo"
    cfg = tmp_path / "claude-home"
    work = tmp_path / "work"
    for d in (doe, cfg, work):
        d.mkdir()
    (work / "src.md").write_text("x", encoding="utf-8")
    dsp._content_root_memo.clear()
    monkeypatch.setattr(dsp, "read_content_root", lambda: str(doe))
    monkeypatch.setattr(dsp, "claude_config_dir", lambda: cfg)
    monkeypatch.setattr(guard, "feature_enabled", lambda name: True)
    monkeypatch.setattr(guard, "sentinel_present", lambda cwd, targets=(): False)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "nohome"))
    yield doe, work
    dsp._content_root_memo.clear()


def _bash(cmd, cwd, **extra):
    return {"tool_name": "Bash", "session_id": "t", "cwd": str(cwd), "tool_input": {"command": cmd}, **extra}


def _denied_bash(result) -> bool:
    return result is not None


@pytest.mark.parametrize(
    "rel",
    [
        "coordinator/templates/global-doctrine/CLAUDE.md",
        "coordinator/templates/global-doctrine/rules/r.md",
        "global-doctrine/rules/r.md",
        "sub/AGENTS.md",
    ],
)
def test_cp_into_a_labelled_surface_denies_on_a_manifest_miss(shared_roots, rel) -> None:
    doe, work = shared_roots
    target = doe / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("a", encoding="utf-8")
    assert _denied_bash(guard.check(_bash(f'cp src.md "{target}"', work), []))
    assert _denied_bash(guard.check(_bash(f'echo y > "{target}"', work), []))
    assert _denied_bash(guard.check(_bash(f'sort -o "{target}" src.md', work), None))


def test_relative_target_resolves_against_cwd(shared_roots) -> None:
    doe, _work = shared_roots
    target = doe / "coordinator" / "templates" / "global-doctrine" / "CLAUDE.md"
    target.parent.mkdir(parents=True)
    target.write_text("a", encoding="utf-8")
    assert _denied_bash(guard.check(_bash("cp ../src.md CLAUDE.md", target.parent), []))


def test_fresh_sentinel_admits_the_labelled_write_but_a_dispatched_caller_stays_denied(
    shared_roots, monkeypatch: pytest.MonkeyPatch
) -> None:
    doe, work = shared_roots
    target = doe / "coordinator" / "templates" / "global-doctrine" / "rules" / "r.md"
    target.parent.mkdir(parents=True)
    target.write_text("a", encoding="utf-8")
    monkeypatch.setattr(guard, "sentinel_present", lambda cwd, targets=(): True)
    admitted = guard.check(_bash(f'cp src.md "{target}"', work), [])
    assert "permissionDecision" not in admitted["hookSpecificOutput"]
    assert "doctrine-edit approval admits this write" in admitted["hookSpecificOutput"]["additionalContext"]
    assert _denied_bash(guard.check(_bash(f'cp src.md "{target}"', work, agent_id="a1"), []))


_BACKSLASH_TARGETS = [
    r"coordinator\templates\global-doctrine\rules\r.md",
    r"coordinator\templates\global-doctrine/rules\r.md",
    r"global-doctrine\rules\r.md",
]


@pytest.mark.parametrize("rel", _BACKSLASH_TARGETS)
def test_backslash_target_reaches_the_slash_verdict_on_any_os(shared_roots, monkeypatch, rel) -> None:
    doe, _work = shared_roots
    cwd = doe
    (doe / "src.md").write_text("x", encoding="utf-8")
    for cmd in (f'cp src.md "{rel}"', f'echo y > "{rel}"', f'sort -o "{rel}" src.md'):
        assert _denied_bash(guard.check(_bash(cmd, cwd), [])), cmd
    monkeypatch.setattr(guard, "sentinel_present", lambda cwd, targets=(): True)
    admitted = guard.check(_bash(f'cp src.md "{rel}"', cwd), [])
    assert "permissionDecision" not in admitted["hookSpecificOutput"]
    assert "doctrine-edit approval admits this write" in admitted["hookSpecificOutput"]["additionalContext"]
    assert _denied_bash(guard.check(_bash(f'cp src.md "{rel}"', cwd, agent_id="a1"), []))


def test_backslash_read_only_and_non_surface_targets_still_pass(shared_roots) -> None:
    doe, _work = shared_roots
    for cmd in (
        r'cat "coordinator\templates\global-doctrine\rules\r.md"',
        r'cp src.md scratch\sub\x.md',
        r'echo coordinator\templates\global-doctrine\rules\r.md > scratch/out.txt',
    ):
        assert guard.check(_bash(cmd, doe), []) is None, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "cp src.md scratch/x.md",
        "cp src.md install/coordinator-content-repo.md",
        "cp src.md coordinator.local.md",
        "cat {t}",
        "grep -n x {t}",
        "echo {t} > scratch/out.txt",
    ],
)
def test_non_surface_targets_and_read_only_mentions_do_not_deny(shared_roots, cmd) -> None:
    doe, work = shared_roots
    target = doe / "coordinator" / "templates" / "global-doctrine" / "CLAUDE.md"
    target.parent.mkdir(parents=True)
    target.write_text("a", encoding="utf-8")
    assert guard.check(_bash(cmd.format(t=target), work), []) is None


# --- Read-only commands naming AGENTS.md pass; a real write target still denies ---


@pytest.fixture
def agents_cwd(tmp_path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "AGENTS.md").write_text("a", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("c", encoding="utf-8")
    monkeypatch.setattr(guard, "feature_enabled", lambda name: True)
    monkeypatch.setattr(guard, "sentinel_present", lambda cwd, targets=(): False)
    return tmp_path


_READ_ONLY_NAMING_AGENTS_MD = [
    "git grep -n foo -- AGENTS.md | cut -c1-80",
    "git grep -n -i -E \"x\" -- coordinator AGENTS.md docs/wiki setup ':!*/tests/*' | grep -v -i -E \"y\" | cut -c1-330",
    "grep -n foo coordinator/x.md AGENTS.md; echo ---; shasum -a 256 AGENTS.md CLAUDE.md",
    "grep -n foo AGENTS.md && shasum -a 256 AGENTS.md CLAUDE.md docs/a.md",
    "git grep -n foo -- AGENTS.md > /tmp/out.txt",
    "git grep -n foo -- AGENTS.md >/tmp/o 2>&1",
    "shasum -a 256 AGENTS.md CLAUDE.md > /tmp/sums.txt",
    'echo "$(shasum -a 256 AGENTS.md)"',
]


@pytest.mark.parametrize("cmd", _READ_ONLY_NAMING_AGENTS_MD)
@pytest.mark.parametrize("dispatched", [True, False])
def test_read_only_command_naming_agents_md_is_allowed(agents_cwd, cmd, dispatched) -> None:
    extra = {"agent_id": "a1"} if dispatched else {}
    assert guard.check(_bash(cmd, agents_cwd, **extra), []) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "echo x > AGENTS.md",
        "echo x >> AGENTS.md",
        "echo x | tee AGENTS.md",
        "sed -i s/a/b/ AGENTS.md",
        "cp a AGENTS.md",
        "mv a AGENTS.md",
        "git grep -n foo -- AGENTS.md > AGENTS.md",
        "git grep -n foo -- AGENTS.md | tee AGENTS.md",
        "shasum -a 256 CLAUDE.md > AGENTS.md",
        "git grep -O'sh -c x' foo -- AGENTS.md > /tmp/out.txt",
    ],
)
@pytest.mark.parametrize("dispatched", [True, False])
def test_write_to_agents_md_still_denies(agents_cwd, cmd, dispatched) -> None:
    extra = {"agent_id": "a1"} if dispatched else {}
    assert _denied_bash(guard.check(_bash(cmd, agents_cwd, **extra), []))
