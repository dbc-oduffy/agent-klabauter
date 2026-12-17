"""ask_brief loading, refusals and JS rendering; GateVerdict.resume_plan emission."""

import hashlib
import os

import pytest

from coordinator_core.ops.dispatch_emit.ask_brief import (
    EM_BRIEF_BYTE_CAP,
    EmBriefRefused,
    EmBrief,
    brief_decl_js,
    check_em_brief_paths,
    load_em_brief,
    receipt_fields,
)
from coordinator_core.ops.dispatch_emit.ask_contract import GateVerdict
from pathlib import Path


def test_all_empty_is_none(tmp_path: Path) -> None:
    assert load_em_brief(tmp_path, brief=None, brief_file=None) is None
    assert load_em_brief(tmp_path, brief="", brief_file="", context=()) is None


def test_brief_and_file_refused_naming_both(tmp_path: Path) -> None:
    with pytest.raises(EmBriefRefused) as e:
        load_em_brief(tmp_path, brief="x", brief_file="b.md")
    assert "--brief" in str(e.value) and "--brief-file" in str(e.value)


def test_missing_context_names_path(tmp_path: Path) -> None:
    with pytest.raises(EmBriefRefused, match="nope.md"):
        load_em_brief(tmp_path, brief="x", brief_file=None, context=["nope.md"])


def test_context_outside_repo_refused(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "out.md").write_text("x")
    with pytest.raises(EmBriefRefused, match="outside"):
        load_em_brief(root, brief="x", brief_file=None, context=["../out.md"])


def test_over_cap_spills_instead_of_refusing(tmp_path: Path) -> None:
    full = "a" * (EM_BRIEF_BYTE_CAP + 1)
    b = load_em_brief(tmp_path, brief=full, brief_file=None)
    assert len(b.text.encode("utf-8")) == EM_BRIEF_BYTE_CAP
    assert len(b.advisories) == 1 and "over" in b.advisories[0]
    spill = tmp_path / b.context[0]
    assert spill.read_text(encoding="utf-8") == full
    assert receipt_fields(b)["advisories"] == list(b.advisories)


def test_over_cap_brief_file_is_its_own_spill(tmp_path: Path) -> None:
    (tmp_path / "big.md").write_text("b" * (EM_BRIEF_BYTE_CAP + 5))
    b = load_em_brief(tmp_path, brief=None, brief_file="big.md")
    assert b.context[0] == "big.md" and len(b.advisories) == 1


def test_under_cap_has_no_advisory(tmp_path: Path) -> None:
    b = load_em_brief(tmp_path, brief="x", brief_file=None)
    assert b.advisories == () and "advisories" not in receipt_fields(b)


def test_brief_file_read_and_empty_refused(tmp_path: Path) -> None:
    (tmp_path / "b.md").write_text("hello")
    b = load_em_brief(tmp_path, brief=None, brief_file="b.md")
    assert b.text == "hello" and b.source == "b.md"
    (tmp_path / "e.md").write_text("  \n")
    with pytest.raises(EmBriefRefused, match="empty"):
        load_em_brief(tmp_path, brief=None, brief_file="e.md")
    with pytest.raises(EmBriefRefused, match="missing.md"):
        load_em_brief(tmp_path, brief=None, brief_file="missing.md")


def test_decl_round_trips_escapes() -> None:
    b = EmBrief(text="it's a \\ path\nline2", source="inline", context=("a/b.md",))
    js = brief_decl_js(b)
    assert js.startswith("const _EM_BRIEF = ")
    assert "\\'" in js and "\\\\" in js and "\\n" in js and "\n" not in js
    assert "Read each context file first: a/b.md" in js


def test_receipt_fields(tmp_path: Path) -> None:
    (tmp_path / "c.md").write_text("c")
    b = load_em_brief(tmp_path, brief="x", brief_file=None, context=["c.md"])
    r = receipt_fields(b)
    assert r["source"] == "inline" and r["context"] == ["c.md"] and len(r["sha256"]) == 64


def test_resume_plan_emitted_as_null_when_unset() -> None:
    assert GateVerdict(arm="s", halt=None).to_json()["resume_plan"] is None
    assert GateVerdict(arm="s", halt=None, resume_plan="docs/plans/p.md").to_json()["resume_plan"] == "docs/plans/p.md"


def _fake_tmp(tmp_path, monkeypatch):
    tmp = tmp_path / "tmp"
    pad = tmp / "claude" / "E--proj" / "1234-uuid" / "scratchpad"
    pad.mkdir(parents=True)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp))
    root = tmp_path / "repo"
    root.mkdir()
    return tmp, pad, root


def test_scratchpad_context_admitted_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "cap.md"
    f.write_text("c")
    b = load_em_brief(root, brief="x", brief_file=None, context=[str(f)], session_id="1234-uuid")
    assert b.context == (f.resolve().as_posix(),)
    assert receipt_fields(b)["context"] == [f.resolve().as_posix()]
    check_em_brief_paths(root, brief_file=None, context=[str(f)], session_id="1234-uuid")


def test_scratchpad_token_resolves_in_its_own_session_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "cap.md"
    f.write_text("c")
    b = load_em_brief(root, brief="x", brief_file=None, context=["<scratchpad>/cap.md"], session_id="1234-uuid")
    assert b.context == (f.resolve().as_posix(),)
    for sid in ("9999-other", ""):
        with pytest.raises(EmBriefRefused):
            load_em_brief(root, brief="x", brief_file=None, context=["<scratchpad>/cap.md"], session_id=sid)


@pytest.mark.parametrize("sid,reason", [("9999-other", "other-session-scratchpad"), ("", "session-id-missing")])
def test_other_or_empty_session_scratchpad_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid, reason) -> None:
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "cap.md"
    f.write_text("c")
    with pytest.raises(EmBriefRefused) as exc:
        load_em_brief(root, brief="x", brief_file=None, context=[str(f)], session_id=sid)
    assert exc.value.reason == reason
    with pytest.raises(EmBriefRefused) as pre:
        check_em_brief_paths(root, brief_file=None, context=[str(f)], session_id=sid)
    assert pre.value.reason == reason and str(pre.value) == str(exc.value)


def test_empty_session_id_names_the_resolver_variables_and_advertises_no_path(tmp_path, monkeypatch) -> None:
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    tmp, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "cap.md"
    f.write_text("c")
    outside = tmp_path / "peer.md"
    outside.write_text("c")
    with pytest.raises(EmBriefRefused) as exc:
        load_em_brief(root, brief="x", brief_file=None, context=[str(f)], session_id="")
    msg = str(exc.value)
    assert "session id" in msg and all(name in msg for name in SESSION_ENV_PRECEDENCE)
    assert "this session's scratchpad" not in msg
    with pytest.raises(EmBriefRefused) as ext:
        load_em_brief(root, brief="x", brief_file=None, context=[str(outside)], session_id="")
    assert ext.value.reason == "outside-repo" and "scratchpad" not in str(ext.value)


_N2_SESSION = "25a92e0d-0f53-4f4e-82ef-4f3843977845"


def _numeric_shape_files(tmp_path, monkeypatch):
    tmp, pad, root = _fake_tmp(tmp_path, monkeypatch)
    n2 = tmp / "claude" / "s" / "725065880003" / "scratchpad" / "f.md"
    uid = tmp / "claude-501" / "s" / "128312995889" / "scratchpad" / "memo.md"
    for f in (n2, uid):
        f.parent.mkdir(parents=True)
        f.write_text("c")
    return root, n2, uid


@pytest.mark.parametrize("getuid_present", [True, False])
def test_numeric_harness_scratch_shapes_are_unsupported_on_every_host(
    tmp_path, monkeypatch, getuid_present
) -> None:
    root, n2, uid = _numeric_shape_files(tmp_path, monkeypatch)
    if not getuid_present and hasattr(os, "getuid"):
        monkeypatch.delattr(os, "getuid")
    for f in (n2, uid):
        for sid in (_N2_SESSION, "725065880003", ""):
            with pytest.raises(EmBriefRefused) as exc:
                load_em_brief(root, brief="x", brief_file=None, context=[str(f)], session_id=sid)
            assert exc.value.reason == "unsupported-scratch-shape"
            assert "/s/<n>/scratchpad" in str(exc.value)


_OWN = "11111111-2222-3333-4444-555555555555"


def _verdict(root, f, sid):
    try:
        load_em_brief(root, brief="x", brief_file=None, context=[str(f)], session_id=sid)
        emit = "admitted"
    except EmBriefRefused as exc:
        emit = exc.reason
    try:
        check_em_brief_paths(root, brief_file=None, context=[str(f)], session_id=sid)
        pre = "admitted"
    except EmBriefRefused as exc:
        pre = exc.reason
    return pre, emit


@pytest.mark.parametrize(
    "layout,sid,expected",
    [
        (("claude", "proj", _OWN, "scratchpad"), _OWN, "admitted"),
        (("claude", "proj", _OWN.upper(), "scratchpad"), _OWN, "admitted"),
        (("claude", "proj", _OWN, "scratchpad"), "99999999-0000-0000-0000-000000000000", "other-session-scratchpad"),
        (("claude", "proj", _OWN, "scratchpad"), "", "session-id-missing"),
        (("claude", "s", "725065880003", "scratchpad"), _N2_SESSION, "unsupported-scratch-shape"),
        (("run-scratch",), _OWN, "outside-repo"),
    ],
)
def test_precheck_and_emit_agree(tmp_path, monkeypatch, layout, sid, expected) -> None:
    tmp, _, root = _fake_tmp(tmp_path, monkeypatch)
    f = tmp.joinpath(*layout) / "f.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("c")
    assert _verdict(root, f, sid) == (expected, expected)


def test_receipt_records_binding_separately_from_existence_and_the_caller_session(
    tmp_path, monkeypatch
) -> None:
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "cap.md"
    f.write_text("c")
    (root / "in.md").write_text("c")
    for name in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "1234-uuid")
    b = load_em_brief(root, brief="x", brief_file=None, context=["in.md", str(f)], session_id="1234-uuid")
    r = receipt_fields(b)
    assert r["caller_session"] == {"id": "1234-uuid", "provenance": "env:CLAUDE_CODE_SESSION_ID"}
    inrepo, own = r["context_checks"]
    assert inrepo["precheck_exists"] is True and inrepo["bound_to_caller"] is None and inrepo["reason"] == "in-repo"
    assert own["precheck_exists"] is True and own["bound_to_caller"] is True and own["reason"] == "own-scratchpad"
    pre = check_em_brief_paths(root, brief_file=None, context=[str(f)], session_id="1234-uuid")
    assert pre[0]["precheck_exists"] is True and pre[0]["bound_to_caller"] is True


def test_unbound_external_file_exists_but_is_never_bound(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import classify_context_path, context_check

    tmp, _, root = _fake_tmp(tmp_path, monkeypatch)
    f = tmp / "claude" / "proj" / "99999999-0000-0000-0000-000000000000" / "scratchpad" / "f.md"
    f.parent.mkdir(parents=True)
    f.write_text("c")
    check = context_check(root, str(f), "1234-uuid")
    assert check["precheck_exists"] is True and check["bound_to_caller"] is False
    assert check["reason"] == "other-session-scratchpad"
    assert not classify_context_path(root, str(f), "1234-uuid").admitted


@pytest.mark.parametrize("sid,expected", [("", "unresolved"), ("zzz-claimed", "unattributed")])
def test_session_provenance_names_the_unresolved_and_claimed_cases(monkeypatch, sid, expected) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import session_provenance
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    for var in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(var, raising=False)
    assert session_provenance(sid) == expected


def test_session_provenance_names_the_transport_carried_identity(monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import session_provenance
    from coordinator_core.session.core import session_identity_override

    sid = "11111111-2222-3333-4444-555555555555"
    with session_identity_override(sid):
        assert session_provenance(sid) == "transport-carried"


def test_backslash_scratchpad_path_is_admitted_for_the_matching_id(tmp_path, monkeypatch) -> None:
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "cap.md"
    f.write_text("c")
    typed = str(f).replace("/", "\\")
    b = load_em_brief(root, brief="x", brief_file=None, context=[typed], session_id="1234-uuid")
    assert b.context == (f.resolve().as_posix(),)


def test_non_scratchpad_temp_and_sibling_repo_still_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp, pad, root = _fake_tmp(tmp_path, monkeypatch)
    other = tmp / "claude" / "E--proj" / "1234-uuid" / "other.md"
    other.write_text("c")
    sibling = tmp_path / "sibling.md"
    sibling.write_text("c")
    for f in (other, sibling):
        with pytest.raises(EmBriefRefused, match="outside the repo root"):
            load_em_brief(root, brief="x", brief_file=None, context=[str(f)])


def test_brief_file_in_scratchpad_still_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    f = pad / "b.md"
    f.write_text("hello")
    with pytest.raises(EmBriefRefused, match="outside the repo root"):
        load_em_brief(root, brief=None, brief_file=str(f))


def test_backslash_context_path_resolves_to_the_same_file(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ctx.md").write_text("c", encoding="utf-8")
    b = load_em_brief(tmp_path, brief="t", brief_file=None, context=["docs\\ctx.md"])
    assert b.context == ("docs/ctx.md",)


@pytest.mark.parametrize("via_file", [False, True])
def test_load_em_brief_reaches_the_real_ruling_gate(tmp_path: Path, via_file: bool) -> None:
    from coordinator_core.rulings import store
    from coordinator_core.rulings.contract import Ruling

    ruling = Ruling(
        id="private-repo-no-relitigate", pm_turn="state/sizings/x.yaml R5", scope=("private",),
        text="This is a private repo; do not relitigate it.", recorded="2026-11-21",
    )
    assert store.append(tmp_path, ruling).get("applied") == [ruling.id]
    refusing = "Whether the private repo needs a licence is pending a PM ruling?"
    kwargs: dict = {"brief": None, "brief_file": "brief.md"} if via_file else {"brief": refusing, "brief_file": None}
    if via_file:
        (tmp_path / "brief.md").write_text(refusing, encoding="utf-8")
    with pytest.raises(EmBriefRefused, match=ruling.id):
        load_em_brief(tmp_path, **kwargs)
    clean = {"brief": None, "brief_file": "clean.md"} if via_file else {"brief": "Read the callers.", "brief_file": None}
    if via_file:
        (tmp_path / "clean.md").write_text("Read the callers.", encoding="utf-8")
    assert load_em_brief(tmp_path, **clean).text == "Read the callers."


@pytest.mark.parametrize(
    "text, accepted",
    [
        ("The prior doc's Open Questions for the PM heading maps to DR-309.", True),
        ("Quoted from the prior doc:\n\n> Open questions for the PM\n> 1. which backend", True),
        ("Quoted from the prior doc:\n\n```\nOpen questions for the PM\n```", True),
        ("Open questions for the PM: which backend wins.", False),
    ],
    ids=["prose-named", "blockquote", "code-fence", "live-ask"],
)
def test_brief_gate_treats_a_quoted_open_questions_heading_as_a_mention(tmp_path: Path, text: str, accepted: bool) -> None:
    if accepted:
        assert load_em_brief(tmp_path, brief=text, brief_file=None).text == text
    else:
        with pytest.raises(EmBriefRefused):
            load_em_brief(tmp_path, brief=text, brief_file=None)


_FLEET_INTAKE_WITNESSES = (
    pytest.param(
        (
        "Prioritize restoring real end-to-end use. FIFA 184 GoalNet exact sizing successor 8bc3a7/fire "
        "311321e9 and FIFA e82818/fire 98e3c8be both died before Plan at workflow.host_start: no unstarted "
        "host-emitted root, after initial M+ workflow-agent emit refusal. Do not duplicate mints. Example-Game-Repo "
        "193 authenticated missing caller on installed engine, vendor=codex works, implicit install imports "
        "missing coordinator_core.session.host_session_registry while live external_registry lookup resolves "
        "provider/role. Related existing incidents: 605b1a child emit (stage parked), 58ea8c adopted "
        "owner/token mismatch, 156c86/2f0bed9d08 repeated terminal_commit params-token (no params before "
        "dispatch), 2647b3/6711fb worker projection drift, fada42 review-blocked (small edits and shell "
        "classifier, pending DoE-owned Claude acknowledgement). Carry existing lineages and coordinate "
        "component owners rather than duplicate edits or runs. Show qualified landed and installed recovery "
        "receipts and replay exact reported paths in isolation with appropriate admission. Preserve all "
        "product execution holds."
        ),
        "7d36befb7c5b237e241f937c48d2384631e4d47f72fbd64227d3cb7e080da30e",
    ),
    pytest.param(
        (
        "FIFA 184 fire 311321e94bf44954ae3a031d2c731561 and FIFA 191 fire 98e3c8becef342bfa8bd40dd46da97a6 "
        "exited at workflow.host_start with ValueError no unstarted host-emitted root. Example-Game-Repo 193 "
        "authenticated submit returned Identity unresolved: missing caller. The same session verified "
        "process-scoped COORDINATOR_AGENT_VENDOR=codex works. Further evidence: 2f0bed9d08 terminal params "
        "token, fada42 small-task guard, 6711fb worker projection, 58ea8c owner token."
        ),
        "56d1b2267072aa2e8562370f9139ee070709bc1bf90ef60c72eae8cc06f6451c",
    ),
)


@pytest.mark.parametrize("em_context, judged_sha256", _FLEET_INTAKE_WITNESSES)
def test_fleet_intake_accepts_historical_incident_context(tmp_path, em_context, judged_sha256):
    from coordinator_core.hooks.submit_engine_ask import _brief_params
    from coordinator_core.rulings import store

    decisions = Path(__file__).resolve().parents[4] / "docs" / "decisions"
    target = tmp_path / "docs" / "decisions"
    target.mkdir(parents=True)
    ruling_ids = (
        "DR-309-unrecorded-review-trails-are-accepted-fo",
        "DR-450-workflow-by-default-em-fronted-rooms",
        "DR-607-em-hand-writes-to-product-code-are-hard",
    )
    for ruling_id in ruling_ids:
        name = ruling_id + ".md"
        (target / name).write_bytes((decisions / name).read_bytes())
    assert {r.id for r in store.load(tmp_path)} == set(ruling_ids)

    request = {
        "ask": "peer-codex-machine-a-184, peer-codex-machine-a-193, and more, across "
        "the fleet, are reporting engine issues.  I expect them to be fixed.  Use the engine.  Fix it",
        "ask_source": "pm",
        "session_id": "01a2721a-8ead-7f12-842a-3e4cd00a12be",
        "em_context": em_context,
    }
    params, refusal = _brief_params({"args": request})
    assert refusal is None
    judged = params["ask_brief"]
    assert hashlib.sha256(judged.encode("utf-8")).hexdigest() == judged_sha256
    brief = load_em_brief(tmp_path, brief=judged, brief_file=None, session_id=request["session_id"])
    assert brief.text == judged

    for ruling_id in ruling_ids:
        deferral = f"Defer to the PM on {ruling_id}."
        with pytest.raises(EmBriefRefused) as caught:
            load_em_brief(tmp_path, brief=judged + "\n\n" + deferral, brief_file=None)
        assert any(loc["ruling"] == ruling_id and loc["kind"] == "deferred"
                   and loc["line"] == 4 for loc in caught.value.locations)


def test_uid_scoped_harness_scratchpad_context_is_unsupported(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_brief

    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    pad = tmp_path / "claude-501" / "s" / "128312995889" / "scratchpad"
    pad.mkdir(parents=True)
    memo = pad / "memo.md"
    memo.write_text("memo\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    verdict = ask_brief.classify_context_path(repo, str(memo), "sess")
    assert verdict.reason == "unsupported-scratch-shape" and not verdict.admitted


def test_scratch_admission_depends_on_bash_guard_helpers_that_still_exist() -> None:
    from coordinator_core.bash_guards._write_bump_applicability import _all_temp_roots
    from coordinator_core.bash_guards.block_subagent_destructive_action import _scratchpad_dir_of

    assert callable(_all_temp_roots) and callable(_scratchpad_dir_of)


def test_scratchpad_token_without_session_id_is_typed_session_id_missing(tmp_path, monkeypatch) -> None:
    _, _, root = _fake_tmp(tmp_path, monkeypatch)
    with pytest.raises(EmBriefRefused) as exc:
        load_em_brief(root, brief="x", brief_file=None, context=["<scratchpad>/cap.md"], session_id="")
    assert exc.value.reason == "session-id-missing"


def test_recompute_precheck_ignores_claimed_verdicts_and_undeclared_paths(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import recompute_precheck

    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    inrepo = root / "a.md"
    inrepo.write_text("c")
    own = pad / "cap.md"
    own.write_text("c")
    forged = [
        {"path": str(inrepo), "precheck_exists": True, "bound_to_caller": True},
        {"path": "not-declared.md", "bound_to_caller": True},
        {"path": str(own), "bound_to_caller": False},
        "junk",
    ]
    got = recompute_precheck(root, forged, [str(inrepo), str(own)], "1234-uuid")
    assert [(c["path"], c["bound_to_caller"]) for c in got] == [(str(inrepo), None), (str(own), True)]
    other = recompute_precheck(root, forged, [str(own)], "9999-other")
    assert other[0]["bound_to_caller"] is False


def test_explicit_param_session_is_recorded_as_explicit_param_not_unattributed(tmp_path, monkeypatch) -> None:
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    for var in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(var, raising=False)
    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    (pad / "cap.md").write_text("c")
    kw = dict(brief="x", brief_file=None, context=[str(pad / "cap.md")], session_id="1234-uuid")
    explicit = load_em_brief(root, session_explicit=True, **kw)
    assert explicit.session_provenance == "explicit-param"
    assert explicit.context_checks[0]["bound_to_caller"] is True
    assert load_em_brief(root, **kw).session_provenance == "unattributed"


def test_context_arrival_recompose_carries_caller_session(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import em_context_record
    from coordinator_core.ops.dispatch_emit.op import _require_em_context_arrival
    from coordinator_core.ops.sizing_intake_contract import em_context_digest

    body = "ctx body"
    em_context_record.record(tmp_path, body)
    params = {"em_context_digest": em_context_digest(body), "session_id": "sess-arrival"}
    brief = _require_em_context_arrival(params, None, tmp_path)
    assert brief.session_id == "sess-arrival" and brief.session_provenance == "explicit-param"
    assert receipt_fields(brief)["caller_session"]


def test_scratchpad_token_for_a_missing_file_is_a_typed_no_such_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import classify_context_path

    _, pad, root = _fake_tmp(tmp_path, monkeypatch)
    verdict = classify_context_path(root, "<scratchpad>/absent.md", "1234-uuid")
    assert not verdict.admitted and "no such file" in verdict.message


def test_scratch_layout_slices_with_the_original_string_length(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import _scratch_layout

    base = tmp_path / "tmpß"
    pad = base / "claude" / "slug" / "sid-1" / "scratchpad"
    pad.mkdir(parents=True)
    f = pad / "m.md"
    f.write_text("x")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(base))
    layout = _scratch_layout(f)
    assert layout is not None and layout[:4] == ("claude", "slug", "sid-1", "scratchpad")
