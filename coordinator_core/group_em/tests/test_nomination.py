"""
Tests for coordinator_core.group_em.nomination -- all five verdict cases (fresh claim, re-entry,
live-incumbent refusal, no-registry-record refusal, and pid-not-running auto-replace), write
atomicity, and that liveness never consults a recorded pid.

Every test points at a tmp_path settings-home / record directory. Writing to the real
`<settings-home>/state/group-em/` would steal the Group-EM from a live peer on this box.
"""

from __future__ import annotations

import json

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.group_em import nomination
from coordinator_core.session import harness_registry
from coordinator_core.session import liveness as _liveness


_REAL_CLAIM = nomination.claim
_SESSION_IS_REAL = nomination._session_is_real
_ENTRY_STATUS = nomination.entry_status


@pytest.fixture(autouse=True)
def _human_entered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verdict tests assume a verified human-typed /group-em; the gate is tested below."""
    monkeypatch.setattr(
        nomination, "claim", lambda *a, **k: _REAL_CLAIM(*a, **{"prompt_id": "p-1", **k})
    )
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})


@pytest.fixture(autouse=True)
def _own_session_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`identify` reads this box's session registry; a developer's real sessions never decide a test."""
    sessions = tmp_path / "claude" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return sessions


@pytest.fixture
def repo_root(tmp_path: Path) -> str:
    root = tmp_path / "repo"
    root.mkdir()
    return str(root)


@pytest.fixture
def record_dir(tmp_path: Path) -> Path:
    d = tmp_path / "group-em-records"
    d.mkdir()
    return d


def test_no_record_claims_it(repo_root, record_dir) -> None:
    result = nomination.claim(repo_root, "sid-new", directory=record_dir)
    assert result == {
        "claimed": True,
        "holder": "sid-new",
        "already_held": False,
        "superseded_incumbent": None,
        "replaced_holder": None,
    }
    on_disk = nomination.read_record(repo_root, record_dir)
    assert on_disk["session_id"] == "sid-new"
    assert "pid" not in on_disk


def test_record_already_names_us_refreshes_and_reports_already_held(repo_root, record_dir) -> None:
    nomination.claim(repo_root, "sid-us", directory=record_dir)
    first = nomination.read_record(repo_root, record_dir)["nominated_at"]

    result = nomination.claim(repo_root, "sid-us", directory=record_dir)

    assert result == {
        "claimed": True,
        "holder": "sid-us",
        "already_held": True,
        "superseded_incumbent": None,
        "replaced_holder": None,
    }
    # Refreshed, not merely left alone -- nominated_at exists on both reads.
    assert nomination.read_record(repo_root, record_dir)["nominated_at"] is not None
    assert first is not None


def test_record_names_another_live_is_taken_over_and_reported(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-incumbent", directory=record_dir)

    monkeypatch.setattr(nomination, "session_live", lambda sid: True)
    monkeypatch.setattr(
        _liveness,
        "_cached_registry_lookup",
        lambda sid: pytest.fail("must not be needed when live"),
    )

    result = nomination.claim(repo_root, "sid-challenger", directory=record_dir)

    assert result["claimed"] is True
    assert result["holder"] == "sid-challenger"
    assert result["superseded_incumbent"] is None
    assert result["displaced_holder"] == "sid-incumbent"
    assert result["displaced_holder_live"] is True
    assert result["displaced"]["live_reason"] == "live"
    assert result["replaced_holder"] is None

    on_disk = nomination.read_record(repo_root, record_dir)
    assert on_disk["session_id"] == "sid-challenger"
    assert on_disk["displaced_holder"] == "sid-incumbent"


def test_record_names_another_no_registry_record_is_taken_over(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    """Absence of registry evidence (no row for the incumbent's session_id at all) stays a
    refusal -- this fleet is multi-machine, and no row is indistinguishable from a session
    on another machine or with its messaging gate off. Never auto-replaced."""
    nomination.claim(repo_root, "sid-incumbent", directory=record_dir)

    monkeypatch.setattr(nomination, "session_live", lambda sid: False)
    monkeypatch.setattr(_liveness, "_cached_registry_lookup", lambda sid: None)

    result = nomination.claim(repo_root, "sid-challenger", directory=record_dir)

    assert result["claimed"] is True
    assert result["holder"] == "sid-challenger"
    assert result["superseded_incumbent"] is None
    assert result["displaced_holder"] == "sid-incumbent"
    assert result["displaced_holder_live"] is False
    assert result["displaced"]["live_reason"] == "no_registry_record"
    assert result["replaced_holder"] is None

    on_disk = nomination.read_record(repo_root, record_dir)
    assert on_disk["session_id"] == "sid-challenger"


def test_record_names_another_pid_not_running_auto_replaces(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    """POSITIVE evidence of death (a harness registry row exists for the incumbent's
    session_id and its pid is not running) auto-replaces -- a dead-but-unreaped record is
    this mode's steady state, not an anomaly. The replacement must be VISIBLE: it lands in
    its own `replaced_holder` field, distinct from `superseded_incumbent` (which stays
    None -- this was not a refusal)."""
    nomination.claim(
        repo_root, "sid-incumbent", peer_name="incumbent-peer", nominated_by="someone",
        directory=record_dir,
    )

    class _Row:
        pid = 999999

    monkeypatch.setattr(nomination, "session_live", lambda sid: False)
    monkeypatch.setattr(_liveness, "_cached_registry_lookup", lambda sid: _Row())

    result = nomination.claim(repo_root, "sid-challenger", directory=record_dir)

    assert result["claimed"] is True
    assert result["holder"] == "sid-challenger"
    assert result["already_held"] is False

    # Not a refusal -- superseded_incumbent stays absent-of-value (None), and the
    # replacement is reported ONLY via its own dedicated field, never folded in here.
    assert result["superseded_incumbent"] is None

    # The visibility contract: `replaced_holder` is populated, names the replaced
    # session, and is a DISTINCT key from `superseded_incumbent`. A test that only
    # checked `claimed is True` would pass a silently-swallowed replacement -- the
    # exact failure mode (a session running under a dead session's Group-EM, caught only
    # by a human noticing a missing statusline glyph) this field exists to prevent.
    assert result["replaced_holder"] is not None
    assert result["replaced_holder"] != result["superseded_incumbent"]
    assert result["replaced_holder"]["session_id"] == "sid-incumbent"
    assert result["replaced_holder"]["peer_name"] == "incumbent-peer"
    assert result["replaced_holder"]["nominated_by"] == "someone"
    assert result["replaced_holder"]["live"] is False
    assert result["replaced_holder"]["live_reason"] == "pid_not_running"

    # The Group-EM was actually claimed -- the record on disk now names the challenger.
    on_disk = nomination.read_record(repo_root, record_dir)
    assert on_disk["session_id"] == "sid-challenger"

    # The trace, not just the ephemeral return dict: re-read the record from disk and
    # confirm the replaced incumbent's identity was persisted there. A caller that
    # discards the return value must still be able to see, on a cold read, that this
    # was a replacement -- never indistinguishable from a repo nobody ever held.
    assert on_disk["replaced_holder_session_id"] == "sid-incumbent"
    assert on_disk["replaced_holder_name"] == "incumbent-peer"
    assert on_disk["replaced_nominated_at"] == result["replaced_holder"]["nominated_at"]
    assert on_disk["replaced_live_reason"] == "pid_not_running"


def test_pid_not_running_replace_leaves_no_trace_on_a_prior_first_claim(
    repo_root, record_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record that was never replaced (the ordinary first-claim/self-refresh path)
    must NOT carry any `replaced_*` keys -- additive only, on the replace branch alone."""
    nomination.claim(repo_root, "sid-solo", directory=record_dir)

    on_disk = nomination.read_record(repo_root, record_dir)
    assert "replaced_holder_session_id" not in on_disk
    assert "replaced_holder_name" not in on_disk
    assert "replaced_nominated_at" not in on_disk
    assert "replaced_live_reason" not in on_disk


# Pin the `_build_record` scoping
# invariant with an on-disk assertion rather than resting on the claim() return dict,
# which would pass even if `replaced_*` leaked into the refresh path.
def test_same_session_refresh_leaves_no_replaced_trace_on_disk(repo_root, record_dir) -> None:
    """A same-session refresh (`already_held: True`) must not carry any `replaced_*`
    key forward on disk -- `_build_record` never emits them, and this asserts the
    written record itself, not the `claim()` return value."""
    nomination.claim(repo_root, "sid-us", directory=record_dir)
    result = nomination.claim(repo_root, "sid-us", directory=record_dir)
    assert result["already_held"] is True

    on_disk = nomination.read_record(repo_root, record_dir)
    assert "replaced_holder_session_id" not in on_disk
    assert "replaced_holder_name" not in on_disk
    assert "replaced_nominated_at" not in on_disk
    assert "replaced_live_reason" not in on_disk


def test_reentry_by_holder_still_reports_already_held_true(repo_root, record_dir) -> None:
    """Re-entry by the current holder is unchanged by the auto-replace split -- it must
    never be mistaken for a replacement of itself."""
    nomination.claim(repo_root, "sid-us", directory=record_dir)

    result = nomination.claim(repo_root, "sid-us", directory=record_dir)

    assert result["claimed"] is True
    assert result["already_held"] is True
    assert result["superseded_incumbent"] is None
    assert result["replaced_holder"] is None


def test_write_is_atomic_no_tmp_file_left_behind(repo_root, record_dir) -> None:
    nomination.claim(repo_root, "sid-a", directory=record_dir)

    leftovers = list(record_dir.glob("*.tmp"))
    assert leftovers == []

    path = nomination._record_path(repo_root, record_dir)
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["session_id"] == "sid-a"


def test_write_atomic_failure_cleans_up_tmp_and_propagates(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(a, b):
        raise OSError("disk full")

    monkeypatch.setattr(nomination.os, "replace", _boom)

    with pytest.raises(OSError):
        nomination.claim(repo_root, "sid-a", directory=record_dir)

    assert list(record_dir.glob("*.tmp")) == []
    # No partial record was left in place of a prior write either.
    assert not nomination._record_path(repo_root, record_dir).exists()


def test_is_live_never_reads_a_recorded_pid(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    """The nomination record carries no `pid` field at all, and even if a caller injected one
    onto a record dict by hand, `is_live` must not consult it -- only `session_id` feeds the
    liveness join.
    """
    record_with_bogus_pid = {
        "version": 1,
        "repo_root": repo_root,
        "session_id": "sid-x",
        "peer_name": None,
        "nominated_at": "2026-08-30T00:00:00Z",
        "nominated_by": None,
        "pid": 1,  # must be ignored entirely
    }

    seen_args = []

    def _fake_session_live(sid) -> bool:
        seen_args.append(sid)
        return True

    monkeypatch.setattr(nomination, "session_live", _fake_session_live)

    result = nomination.is_live(record_with_bogus_pid)

    assert result.live is True
    assert result.live_reason == "live"
    # Only the session_id was passed through -- never anything pid-shaped.
    assert seen_args == ["sid-x"]


def test_is_live_consults_registry_at_most_once_per_call(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 8 (overengineering-reviewer): `is_live` must not read the harness registry
    twice to answer one question -- `session_live`'s own Source-0 check and the not-live
    reason label must share ONE registry consult, not two independent `snapshot()` scans.
    Forces `_liveness`'s TTL cache to be genuinely cold (never populated by `session_live`
    for this sid) and counts calls into `harness_registry.snapshot` -- the ONE scan
    `harness_registry.lookup`/`_cached_registry_lookup` are both defined over.
    """
    nomination.claim(repo_root, "sid-incumbent", directory=record_dir)

    # Force the TTL cache cold so this run's single scan is attributable to this call only.
    monkeypatch.setattr(_liveness, "_registry_snapshot_cache", None)
    monkeypatch.setattr(_liveness, "_registry_snapshot_cache_at", None)

    scan_calls = []
    real_snapshot = harness_registry.snapshot

    def _counting_snapshot():
        scan_calls.append(1)
        return real_snapshot()

    monkeypatch.setattr(harness_registry, "snapshot", _counting_snapshot)

    record = nomination.read_record(repo_root, record_dir)
    nomination.is_live(record)

    assert len(scan_calls) == 1


def test_built_record_never_carries_a_pid_field(repo_root, record_dir) -> None:
    nomination.claim(repo_root, "sid-a", directory=record_dir)
    record = nomination.read_record(repo_root, record_dir)
    assert "pid" not in record


def test_claim_response_never_carries_a_pid_field(repo_root, record_dir) -> None:
    result = nomination.claim(repo_root, "sid-a", directory=record_dir)
    assert "pid" not in json.dumps(result)


def _stub_live(monkeypatch, live, reason) -> None:
    monkeypatch.setattr(
        nomination, "is_live", lambda record: nomination.LivenessResult(live, reason)
    )


def test_who_returns_none_without_record(repo_root, record_dir) -> None:
    assert nomination.who(repo_root, record_dir) is None


def test_who_annotates_from_is_live_only(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    _stub_live(monkeypatch, False, "pid_not_running")
    out = nomination.who(repo_root, record_dir)
    assert out["session_id"] == "sid-h"
    assert out["live"] is False
    assert out["live_reason"] == "pid_not_running"


def test_standing_no_match_for_non_holder(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    _stub_live(monkeypatch, True, "live")
    monkeypatch.setattr(nomination.session_registry, "read_rows", lambda: [])
    assert nomination.standing(repo_root, "sid-other", record_dir)["standing"] == "no_match"
    assert nomination.standing(repo_root, "", record_dir)["standing"] == "no_match"


def test_standing_live_by_id_and_by_unique_name(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    _stub_live(monkeypatch, True, "live")
    row = type("Row", (), {"session_id": "sid-h", "name": "alice"})()
    monkeypatch.setattr(nomination.session_registry, "read_rows", lambda: [row])
    assert nomination.standing(repo_root, "sid-h", record_dir)["standing"] == "live"
    assert nomination.standing(repo_root, "alice", record_dir)["standing"] == "live"


def test_standing_ambiguous_name_is_no_match(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    _stub_live(monkeypatch, True, "live")
    rows = [
        type("Row", (), {"session_id": "sid-h", "name": "dup"})(),
        type("Row", (), {"session_id": "sid-x", "name": "dup"})(),
    ]
    monkeypatch.setattr(nomination.session_registry, "read_rows", lambda: rows)
    assert nomination.standing(repo_root, "dup", record_dir)["standing"] == "no_match"


def test_standing_not_live_when_is_live_says_pid_not_running(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    _stub_live(monkeypatch, False, "pid_not_running")
    out = nomination.standing(repo_root, "sid-h", record_dir)
    assert out["standing"] == "not_live"
    assert out["live_reason"] == "pid_not_running"


def test_standing_none_without_record(repo_root, record_dir) -> None:
    assert nomination.standing(repo_root, "sid-h", record_dir) is None


def test_claim_without_prompt_id_refuses_and_writes_nothing(repo_root, record_dir) -> None:
    with pytest.raises(nomination.NotHumanEnteredError):
        _REAL_CLAIM(repo_root, "sid-new", directory=record_dir)
    assert nomination.read_record(repo_root, record_dir) is None


def test_claim_records_pending_entry_evidence(repo_root, record_dir) -> None:
    _REAL_CLAIM(repo_root, "sid-new", directory=record_dir, prompt_id="p-9", now=1_700_000_000.0)
    record = nomination.read_record(repo_root, record_dir)
    assert record["entered_via"] == "human-slash-command"
    assert record["entry_evidence"] == {
        "status": "pending", "prompt_id": "p-9", "claimed_at": "2023-11-14T22:13:20Z",
    }


def test_home_start_claim_writes_kind_and_claimed_at_only(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: None)
    _REAL_CLAIM(repo_root, "sid-new", directory=record_dir, entry_kind="home-start", now=1_700_000_000.0)
    record = nomination.read_record(repo_root, record_dir)
    assert record["entered_via"] == "home-start"
    assert record["entry_evidence"] == {"kind": "home-start", "claimed_at": "2023-11-14T22:13:20Z"}


def test_home_start_refusal_reason_raises_and_writes_nothing(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: "cwd-outside-home")
    with pytest.raises(nomination.NotHumanEnteredError, match="cwd-outside-home"):
        _REAL_CLAIM(repo_root, "sid-new", directory=record_dir, entry_kind="home-start")
    assert nomination.read_record(repo_root, record_dir) is None
    assert not nomination._box_record_path(record_dir).exists()


@pytest.mark.parametrize(
    "kwargs", [{"entry_kind": "home-start", "prompt_id": "p-1"}, {"entry_kind": "bogus"}]
)
def test_entry_kind_with_prompt_id_or_unknown_kind_raises(kwargs, repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: None)
    with pytest.raises(nomination.NotHumanEnteredError):
        _REAL_CLAIM(repo_root, "sid-new", directory=record_dir, **kwargs)
    assert nomination.read_record(repo_root, record_dir) is None


def test_prompt_id_claim_record_is_unchanged_by_entry_kind_support(repo_root, record_dir) -> None:
    _REAL_CLAIM(repo_root, "sid-new", directory=record_dir, prompt_id="p-9", now=1_700_000_000.0)
    record = nomination.read_record(repo_root, record_dir)
    assert record["entered_via"] == "human-slash-command"
    assert set(record["entry_evidence"]) == {"status", "prompt_id", "claimed_at"}


def test_identify_names_the_evidence_kind(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_registry_name(monkeypatch)
    _stub_live(monkeypatch, True, "live")
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: None)
    _REAL_CLAIM(repo_root, "sid-h", peer_name="gem-1", directory=record_dir, entry_kind="home-start")
    live = nomination.identify(repo_root, record_dir)["line"]
    assert "its start in the group-em home is verified" in live and "human-typed" not in live
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "rejected"})
    unverified = nomination.identify(repo_root, record_dir)["line"]
    assert "its start in the group-em home is not verified" in unverified
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "pending"})
    assert nomination.identify(repo_root, record_dir)["state"] == "live"
    for stale in record_dir.rglob("*.json"):
        stale.unlink()
    _REAL_CLAIM(repo_root, "sid-h", peer_name="gem-1", directory=record_dir, prompt_id="p-1")
    pending = nomination.identify(repo_root, record_dir)
    assert pending["state"] == "pending" and "ordinary peer" not in pending["line"]
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})
    assert "its human-typed /group-em is verified" in nomination.identify(repo_root, record_dir)["line"]


@pytest.mark.parametrize("sid", ["*", "a?c", "[ab]", "../x", "a/b", "a\\b", "", "a b"])
def test_claim_rejects_non_token_session_ids(sid, repo_root, record_dir) -> None:
    with pytest.raises(nomination.NotHumanEnteredError):
        _REAL_CLAIM(repo_root, sid, directory=record_dir, prompt_id="p-1")
    assert nomination.read_record(repo_root, record_dir) is None


def test_rejected_standing_is_no_standing(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "rejected"})
    _stub_live(monkeypatch, True, "live")
    assert nomination.who(repo_root, record_dir)["entry_status"] == "rejected"
    assert nomination.standing(repo_root, "sid-h", record_dir)["standing"] == "no_match"
    assert nomination.read_authoritative(repo_root, record_dir) is None


def test_claim_writes_the_box_record_and_a_claim_elsewhere_takes_it(tmp_path: Path, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    repo_a.mkdir()
    repo_b.mkdir()
    _stub_live(monkeypatch, True, "live")
    nomination.claim(str(repo_a), "sid-a", directory=record_dir)
    assert nomination.box_holder(record_dir)["session_id"] == "sid-a"

    nomination.claim(str(repo_b), "sid-b", directory=record_dir)
    box = nomination.box_holder(record_dir)
    assert box["session_id"] == "sid-b" and box["live"] is True
    # repo a's per-repo record still names sid-a: stale against the box holder, not a rival.
    assert nomination.read_record(str(repo_a.resolve()), record_dir)["session_id"] == "sid-a"


def test_box_record_is_not_listed_as_a_repo_record(repo_root, record_dir) -> None:
    nomination.claim(repo_root, "sid-a", directory=record_dir)
    assert [p.name for p in record_dir.glob("*.json")] == [nomination._record_path(repo_root, record_dir).name]


def test_box_holder_none_without_record_or_unverified(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    assert nomination.box_holder(record_dir) is None
    nomination.claim(repo_root, "sid-h", directory=record_dir)
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "pending"})
    assert nomination.box_holder(record_dir) is None


def _reject_sid(monkeypatch, bad_sid) -> None:
    monkeypatch.setattr(
        nomination,
        "entry_status",
        lambda rec, *a, **k: {"status": "rejected" if rec.get("session_id") == bad_sid else "verified"},
    )


def test_rejected_box_claim_over_verified_holder_leaves_the_verified_holder(tmp_path: Path, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_real, repo_probe = tmp_path / "real", tmp_path / "probe"
    repo_real.mkdir()
    repo_probe.mkdir()
    _no_registry_name(monkeypatch)
    _stub_live(monkeypatch, True, "live")
    nomination.claim(str(repo_real), "sid-real", peer_name="gem", directory=record_dir)
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: None)
    _REAL_CLAIM(str(repo_probe), "sid-probe", directory=record_dir, entry_kind="home-start")
    assert nomination._box_record_path(record_dir).read_text(encoding="utf-8").count("sid-probe")
    _reject_sid(monkeypatch, "sid-probe")

    box = nomination.box_holder(record_dir)
    assert box["session_id"] == "sid-real" and box["live"] is True
    out = nomination.identify(str(repo_real), record_dir)
    assert out["state"] == "live" and out["holder"]["session_id"] == "sid-real"
    probe_view = nomination.identify(str(repo_probe), record_dir)
    assert probe_view["holder"]["session_id"] == "sid-real" and probe_view["repo_record"] == "stale"


def test_rejected_box_claim_with_no_verified_repo_record_is_none(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-probe", directory=record_dir)
    _reject_sid(monkeypatch, "sid-probe")
    assert nomination.box_holder(record_dir) is None


def test_rejected_newer_repo_record_is_skipped_for_an_older_verified_one(tmp_path: Path, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_old, repo_probe = tmp_path / "old", tmp_path / "probe"
    repo_old.mkdir()
    repo_probe.mkdir()
    _no_registry_name(monkeypatch)
    _stub_live(monkeypatch, True, "live")
    nomination.claim(str(repo_old), "sid-real", directory=record_dir)
    nomination.claim(str(repo_probe), "sid-probe", directory=record_dir)
    nomination._box_record_path(record_dir).unlink()
    box_path = nomination._box_record_path(record_dir)
    box_path.write_text('{"session_id": "sid-box-rejected"}', encoding="utf-8")
    monkeypatch.setattr(
        nomination,
        "entry_status",
        lambda rec, *a, **k: {
            "status": "verified" if rec.get("session_id") == "sid-real" else "rejected"
        },
    )
    assert nomination.box_holder(record_dir)["session_id"] == "sid-real"


def _no_registry_name(monkeypatch) -> None:
    monkeypatch.setattr(_liveness, "_cached_registry_lookup", lambda sid: None)


def test_identify_vacant(repo_root, record_dir) -> None:
    out = nomination.identify(repo_root, record_dir)
    assert out == {"state": "vacant", "holder": None, "source": None, "repo_record": "absent", "line": None}


def test_identify_box_holder_live_marks_another_repos_record_stale(tmp_path: Path, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    repo_a.mkdir()
    repo_b.mkdir()
    _no_registry_name(monkeypatch)
    _stub_live(monkeypatch, True, "live")
    nomination.claim(str(repo_a), "sid-old", peer_name="old-em", directory=record_dir)
    nomination.claim(str(repo_b), "sid-gem", peer_name="gem-1", directory=record_dir)

    out = nomination.identify(str(repo_a), record_dir)
    assert out["state"] == "live" and out["source"] == "box"
    assert out["holder"] == {"session_id": "sid-gem", "name": "gem-1"}
    assert out["repo_record"] == "stale"
    assert "gem-1" in out["line"] and "old-em" not in out["line"]
    assert nomination.identify(str(repo_b), record_dir)["repo_record"] == "current"


def test_identify_ended_holder(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_registry_name(monkeypatch)
    nomination.claim(repo_root, "sid-h", peer_name="gem-1", directory=record_dir)
    _stub_live(monkeypatch, False, "pid_not_running")
    out = nomination.identify(repo_root, record_dir)
    assert out["state"] == "ended" and "has ended" in out["line"]


def test_identify_unverified_record(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_registry_name(monkeypatch)
    nomination.claim(repo_root, "sid-h", peer_name="gem-1", directory=record_dir)
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "rejected"})
    out = nomination.identify(repo_root, record_dir)
    assert out["state"] == "unverified" and "unverified" in out["line"]


def test_identify_falls_back_to_a_verified_pre_box_repo_record(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_registry_name(monkeypatch)
    _stub_live(monkeypatch, True, "live")
    nomination.claim(repo_root, "sid-h", peer_name="gem-1", directory=record_dir)
    nomination._box_record_path(record_dir).unlink()
    out = nomination.identify(repo_root, record_dir)
    assert out["source"] == "repo" and out["state"] == "live" and out["repo_record"] == "current"


def test_every_identify_line_fits_the_doe_head_leg_budget(tmp_path: Path, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    # DoE's SessionStart head-leg byte budget assumes <= 250 bytes for a 64-char holder name.
    name = "n" * 64
    monkeypatch.setattr(_liveness, "_cached_registry_lookup", lambda sid: None)
    repo = tmp_path / "r"
    repo.mkdir()
    lines = []
    nomination.claim(str(repo), "sid-h", peer_name=name, directory=record_dir)
    for status, live in (("verified", True), ("verified", False), ("rejected", True)):
        monkeypatch.setattr(nomination, "entry_status", lambda *a, _s=status, **k: {"status": _s})
        _stub_live(monkeypatch, live, "live" if live else "pid_not_running")
        lines.append(nomination.identify(str(repo), record_dir)["line"])
    assert len({line for line in lines}) == 3
    assert all(name in line and len(line.encode("utf-8")) <= 250 for line in lines), [
        len(line.encode("utf-8")) for line in lines
    ]


def test_claim_with_a_fabricated_session_id_writes_nothing(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nomination, "_session_is_real", _SESSION_IS_REAL)
    monkeypatch.setattr(nomination.session_registry, "find_registry_row", lambda sid: None)
    monkeypatch.setattr(nomination.human_entry, "transcript_paths", lambda sid: [])
    with pytest.raises(nomination.NotHumanEnteredError):
        _REAL_CLAIM(repo_root, "sid-fabricated", directory=record_dir, prompt_id="p-1")
    assert list(record_dir.rglob("*.json")) == []


_CODEX_SID = "01a228be-0237-7ab2-a3ac-ce6c692b9f26"
_CODEX_CLAIM_TIME = 1_764_442_800.0


@pytest.fixture
def native_rollout(repo_root, tmp_path, monkeypatch):
    from coordinator_core.group_em import gem_home

    codex_home = tmp_path / "codex"
    day = codex_home / "sessions" / "2026" / "11" / "29"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(gem_home, "resolve_home", lambda: Path(repo_root))
    monkeypatch.setattr(nomination, "claim", _REAL_CLAIM)
    monkeypatch.setattr(nomination, "entry_status", _ENTRY_STATUS)
    monkeypatch.setattr(nomination, "_session_is_real", _SESSION_IS_REAL)
    monkeypatch.setattr(nomination.session_registry, "find_registry_row", lambda sid: None)
    path = day / f"rollout-2026-11-29T19-17-50-{_CODEX_SID}.jsonl"
    metadata = {
        "id": _CODEX_SID,
        "timestamp": "2026-11-29T19:17:50Z",
        "cwd": repo_root,
        "source": "vscode",
        "originator": "codex-tui",
        "thread_source": "user",
    }
    return path, metadata


def _native_header(metadata):
    return json.dumps({"type": "session_meta", "payload": metadata}) + "\n"


def test_nomination_verifies_native_interactive_home_start(native_rollout, repo_root, record_dir):
    path, metadata = native_rollout
    path.write_text(_native_header(metadata), encoding="utf-8")
    result = nomination.claim(
        repo_root, _CODEX_SID, directory=record_dir, entry_kind="home-start", now=_CODEX_CLAIM_TIME
    )
    assert result["claimed"] is True
    record = nomination.read_record(repo_root, record_dir)
    verdict = nomination.entry_status(record, _CODEX_CLAIM_TIME, record_dir)
    assert verdict["status"] == "verified"
    assert (verdict["uuid"], verdict["cwd"], verdict["transcript"]) == (_CODEX_SID, repo_root, str(path))
    assert nomination.read_authoritative(repo_root, record_dir, _CODEX_CLAIM_TIME) == record


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": "11111111-2222-4333-8444-555555555555"},
        {"cwd": ".."},
        {"cwd": None},
        {"source": "exec"},
        {"source": {"subagent": {"thread_spawn": {}}}},
        {"parent_thread_id": "11111111-2222-4333-8444-555555555555"},
    ],
    ids=["wrong-uuid", "relative-cwd", "outside-home", "headless", "subagent", "has-parent"],
)
def test_nomination_rejects_contradictory_native_evidence(
    native_rollout, repo_root, record_dir, overrides
):
    path, metadata = native_rollout
    if "cwd" in overrides and overrides["cwd"] is None:
        overrides = {"cwd": str(Path(repo_root).parent)}
    path.touch()
    assert nomination.claim(
        repo_root, _CODEX_SID, directory=record_dir, entry_kind="home-start", now=_CODEX_CLAIM_TIME
    )["claimed"]
    record = nomination.read_record(repo_root, record_dir)
    path.write_text(_native_header({**metadata, **overrides}), encoding="utf-8")
    verdict = nomination.entry_status(record, _CODEX_CLAIM_TIME + 1, record_dir)
    assert verdict["status"] == "rejected"
    assert nomination.read_authoritative(repo_root, record_dir, _CODEX_CLAIM_TIME + 1) is None
    with pytest.raises(nomination.NotHumanEnteredError):
        nomination.claim(repo_root, _CODEX_SID, directory=record_dir, entry_kind="home-start")
    assert nomination.read_record(repo_root, record_dir) == record


@pytest.mark.parametrize("evidence_arrives", [False, True], ids=["spoofed-text", "genuine-header"])
def test_nomination_native_grace_window(native_rollout, repo_root, record_dir, evidence_arrives):
    path, metadata = native_rollout
    header = _native_header(metadata)
    initial = header[:-1] if evidence_arrives else json.dumps(
        {"type": "event_msg", "payload": {"type": "user_message", "message": header}}
    ) + "\n" + header
    path.write_text(initial, encoding="utf-8")
    nomination.claim(
        repo_root, _CODEX_SID, directory=record_dir, entry_kind="home-start", now=_CODEX_CLAIM_TIME
    )
    record = nomination.read_record(repo_root, record_dir)
    assert nomination.entry_status(record, _CODEX_CLAIM_TIME + 1, record_dir)["status"] == "pending"
    if evidence_arrives:
        with path.open("a", encoding="utf-8") as rollout:
            rollout.write("\n")
        assert nomination.read_authoritative(repo_root, record_dir, _CODEX_CLAIM_TIME + 2) == record
    else:
        assert nomination.entry_status(record, _CODEX_CLAIM_TIME + 60, record_dir)["status"] == "rejected"
        assert nomination.read_authoritative(repo_root, record_dir, _CODEX_CLAIM_TIME + 60) is None


@pytest.mark.parametrize("known", ["registry", "transcript"])
def test_claim_with_a_known_session_id_is_accepted(known, repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nomination, "_session_is_real", _SESSION_IS_REAL)
    row = object() if known == "registry" else None
    monkeypatch.setattr(nomination.session_registry, "find_registry_row", lambda sid: row)
    paths = ["t.jsonl"] if known == "transcript" else []
    monkeypatch.setattr(nomination.human_entry, "transcript_paths", lambda sid: paths)
    _REAL_CLAIM(repo_root, "sid-known", directory=record_dir, prompt_id="p-1")
    assert nomination.read_record(repo_root, record_dir)["session_id"] == "sid-known"


_NOW = 1_800_000_000.0


def _publish(record_dir, box_id, sessions, ok: bool = True, fetched_at=_NOW) -> None:
    nomination.remote_roster._write_snapshot(record_dir, box_id, ok, sessions, fetched_at)


def _gem_row(sid: str = "sid-remote", name: str = "group-em-56", status: str = "busy") -> dict[str, str]:
    return {"session_id": sid, "name": name, "cwd": "/x", "status": status, "address": "addr"}


def _claim_local(repo_root, record_dir, monkeypatch, live) -> None:
    _no_registry_name(monkeypatch)
    _stub_live(monkeypatch, live, "live" if live else "pid_not_running")
    nomination.claim(repo_root, "sid-local", peer_name="gem", directory=record_dir)


def _fleet(record_dir):
    return nomination.fleet_holder(record_dir, now=_NOW, local_id="box-me")


def test_fleet_holder_names_a_vendor_prefixed_group_em(record_dir) -> None:
    _publish(record_dir, "box-win", [_gem_row("sid-grok", "grok-group-em"), _gem_row("sid-other", "coordinator-content-repo-em")])
    out = _fleet(record_dir)
    assert out["session_id"] == "sid-grok" and out["peer_name"] == "grok-group-em"


def test_fleet_holder_names_a_multi_token_seat_and_refuses_non_seats(record_dir) -> None:
    _publish(record_dir, "box-win", [
        _gem_row("sid-asst", "group-em-assistant"), _gem_row("sid-worker", "worker-group-em-1"),
    ])
    assert _fleet(record_dir) is None
    _publish(record_dir, "box-win", [_gem_row("sid-codex", "group-em-codex-machine-a-130")])
    out = _fleet(record_dir)
    assert out["session_id"] == "sid-codex" and out["peer_name"] == "group-em-codex-machine-a-130"


def test_fleet_holder_names_the_remote_gem_when_the_local_holder_is_not_live(
    repo_root, record_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim_local(repo_root, record_dir, monkeypatch, live=False)
    _publish(record_dir, "box-win", [_gem_row(), _gem_row("sid-peer", "coordinator-content-repo-em")])
    out = _fleet(record_dir)
    assert out["session_id"] == "sid-remote" and out["peer_name"] == "group-em-56"
    assert out["box_id"] == "box-win" and out["remote"] is True and out["live"] is True
    assert nomination.box_holder(record_dir)["live"] is False


def test_fleet_holder_prefers_the_live_local_holder(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _claim_local(repo_root, record_dir, monkeypatch, live=True)
    _publish(record_dir, "box-win", [_gem_row()])
    out = _fleet(record_dir)
    assert out["session_id"] == "sid-local" and out["remote"] is False


def test_fleet_holder_is_none_when_no_box_shows_a_live_gem(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _claim_local(repo_root, record_dir, monkeypatch, live=False)
    assert _fleet(record_dir) is None
    _publish(record_dir, "box-win", [_gem_row("sid-peer", "coordinator-content-repo-em")])
    _publish(record_dir, "box-ended", [_gem_row(status="ended")])
    assert _fleet(record_dir) is None


def test_fleet_holder_ignores_an_unreachable_or_stale_snapshot(record_dir) -> None:
    _publish(record_dir, "box-down", [_gem_row()], ok=False)
    _publish(record_dir, "box-old", [_gem_row()], fetched_at=_NOW - 10_000)
    assert _fleet(record_dir) is None


def test_fleet_holder_with_no_local_record_still_finds_the_remote_gem(record_dir) -> None:
    _publish(record_dir, "box-win", [_gem_row()])
    assert _fleet(record_dir)["peer_name"] == "group-em-56"


def test_fleet_holder_never_reports_this_boxs_own_snapshot_as_remote(record_dir) -> None:
    _publish(record_dir, "box-me", [_gem_row()])
    assert _fleet(record_dir) is None


def test_fleet_holder_remote_tie_goes_to_the_session_the_local_holder_names(
    repo_root, record_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claim_local(repo_root, record_dir, monkeypatch, live=False)
    _publish(record_dir, "box-a", [_gem_row("sid-other", "group-em-01")])
    _publish(record_dir, "box-b", [_gem_row("sid-local", "group-em-02")])
    assert _fleet(record_dir)["session_id"] == "sid-local"


@pytest.fixture
def far_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _register_far(box_id: str, host: str) -> None:
    from coordinator_core.group_em import box_registry

    box_registry.register(
        f"/far/{box_id}", {}, box_id=box_id,
        transport={"kind": "ssh", "host": host, "invoke": "/far/bin/coordinator-invoke"},
    )


def _far_runner(replies: dict, calls: list):
    """A box_transport runner answering per ssh host with an `identity` payload, or failing."""
    import subprocess

    def run(argv, timeout):
        host = argv[-2]
        calls.append((host, argv[-1], timeout))
        reply = replies[host]
        if reply is None:
            return subprocess.CompletedProcess(argv, 255, "", "unreachable")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"identity": reply}), "")

    return run


def _identity(
    state: str = "live", sid: str = "sid-far", name: str = "group-em-92",
    nominated_at: str | None = None, **extra,
) -> dict:
    holder = {"session_id": sid, "name": name}
    if nominated_at is not None:
        holder["nominated_at"] = nominated_at
    return {"state": state, "holder": holder, "source": "box", **extra}


def _local_claim_at(repo_root, record_dir, sid: str, nominated_at: str) -> None:
    nomination.claim(repo_root, sid, directory=record_dir)
    record = nomination.read_record(repo_root, record_dir)
    nomination._write_claim(repo_root, {**record, "nominated_at": nominated_at}, record_dir)


def test_who_fleet_newer_local_beats_older_far_and_the_far_box_is_still_read(
    repo_root, record_dir, far_home
) -> None:
    _register_far("box-far", "far-host")
    _local_claim_at(repo_root, record_dir, "sid-local", "2026-11-29T12:00:00Z")
    calls: list = []
    runner = _far_runner({"far-host": _identity(nominated_at="2026-11-29T11:00:00Z")}, calls)
    out = nomination.who_fleet(repo_root, record_dir, runner)
    assert out["session_id"] == "sid-local" and out["remote"] is False
    assert out["entry_status"] == "verified" and out["nominated_at"] == "2026-11-29T12:00:00Z"
    assert out["box_id"] == nomination.box_registry.local_box_id()
    assert [c[0] for c in calls] == ["far-host"]


def test_who_fleet_newer_far_displaces_the_local_record(repo_root, record_dir, far_home) -> None:
    _register_far("box-far", "far-host")
    _local_claim_at(repo_root, record_dir, "sid-local", "2026-11-29T11:00:00Z")
    runner = _far_runner({"far-host": _identity(nominated_at="2026-11-29T12:00:00Z")}, [])
    out = nomination.who_fleet(repo_root, record_dir, runner)
    assert (out["box_id"], out["session_id"], out["remote"]) == ("box-far", "sid-far", True)
    assert out["nominated_at"] == "2026-11-29T12:00:00Z" and out["entry_status"] == "verified"


@pytest.mark.parametrize("far_stamp", [None, "not-a-date", ""], ids=["absent", "malformed", "empty"])
def test_who_fleet_far_row_without_a_parseable_stamp_never_outranks_a_local_row(
    repo_root, record_dir, far_home, far_stamp
) -> None:
    _register_far("box-far", "far-host")
    _local_claim_at(repo_root, record_dir, "sid-local", "2001-01-01T00:00:00Z")
    runner = _far_runner({"far-host": _identity(nominated_at=far_stamp)}, [])
    assert nomination.who_fleet(repo_root, record_dir, runner)["session_id"] == "sid-local"


def test_who_fleet_far_row_without_a_stamp_stands_alone_when_nothing_else_ranks(
    repo_root, record_dir, far_home
) -> None:
    _register_far("box-far", "far-host")
    out = nomination.who_fleet(repo_root, record_dir, _far_runner({"far-host": _identity()}, []))
    assert out["session_id"] == "sid-far" and out["nominated_at"] is None


def test_who_fleet_tie_goes_to_the_lowest_box_id(repo_root, record_dir, far_home, monkeypatch) -> None:
    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda *a, **k: "box-m")
    stamp = "2026-11-29T12:00:00Z"
    _register_far("box-z", "host-z")
    _register_far("box-a", "host-a")
    _local_claim_at(repo_root, record_dir, "sid-local", stamp)
    runner = _far_runner(
        {"host-z": _identity(sid="sid-z", nominated_at=stamp),
         "host-a": _identity(sid="sid-a", nominated_at=stamp)}, [],
    )
    assert nomination.who_fleet(repo_root, record_dir, runner)["box_id"] == "box-a"
    runner = _far_runner({"host-z": _identity(sid="sid-z", nominated_at=stamp), "host-a": None}, [])
    assert nomination.who_fleet(repo_root, record_dir, runner)["box_id"] == "box-m"


def test_fleet_rank_breaks_a_box_tie_on_session_id() -> None:
    rows = [
        {"box_id": "b", "session_id": "s-2", "nominated_at": "2026-11-29T12:00:00Z"},
        {"box_id": "b", "session_id": "s-1", "nominated_at": "2026-11-29T12:00:00Z"},
        {"box_id": "a", "session_id": "s-9", "nominated_at": "2026-11-29T11:59:59Z"},
    ]
    assert min(rows, key=nomination._fleet_rank)["session_id"] == "s-1"


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_who_fleet_local_pending_or_rejected_record_never_ranks(
    repo_root, record_dir, far_home, monkeypatch: pytest.MonkeyPatch, status
) -> None:
    _register_far("box-far", "far-host")
    nomination.claim(repo_root, "sid-local", directory=record_dir)
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": status})
    runner = _far_runner({"far-host": _identity(nominated_at="2001-01-01T00:00:00Z")}, [])
    out = nomination.who_fleet(repo_root, record_dir, runner)
    assert out["session_id"] == "sid-far"
    assert nomination.who_fleet(repo_root, record_dir, _far_runner({"far-host": None}, [])) is None


def test_who_fleet_local_leg_reads_the_box_holder_before_the_repo_record(
    tmp_path: Path, repo_root, record_dir, far_home
) -> None:
    other = tmp_path / "other-repo"
    other.mkdir()
    nomination.claim(repo_root, "sid-stale", directory=record_dir)
    nomination.claim(str(other), "sid-box", directory=record_dir)
    out = nomination.who_fleet(repo_root, record_dir, _far_runner({}, []))
    assert out["session_id"] == "sid-box" and out["remote"] is False


def test_who_fleet_local_leg_falls_back_to_a_verified_pre_box_repo_record(
    repo_root, record_dir, far_home
) -> None:
    nomination.claim(repo_root, "sid-repo", directory=record_dir)
    nomination._box_record_path(record_dir).unlink()
    out = nomination.who_fleet(repo_root, record_dir, _far_runner({}, []))
    assert out["session_id"] == "sid-repo" and out["entry_status"] == "verified"
    assert "live" in out and out["remote"] is False


def test_who_fleet_drops_a_far_holder_whose_entry_is_not_verified(repo_root, record_dir, far_home) -> None:
    _register_far("box-far", "far-host")
    runner = _far_runner({"far-host": _identity(entry_status="pending", nominated_at="2026-11-29T12:00:00Z")}, [])
    assert nomination.who_fleet(repo_root, record_dir, runner) is None
    runner = _far_runner({"far-host": _identity(entry_status="verified", nominated_at="2026-11-29T12:00:00Z")}, [])
    assert nomination.who_fleet(repo_root, record_dir, runner)["session_id"] == "sid-far"


def test_who_fleet_falls_back_to_the_live_far_group_em(repo_root, record_dir, far_home) -> None:
    _register_far("box-far", "far-host")
    calls: list = []
    out = nomination.who_fleet(repo_root, record_dir, _far_runner({"far-host": _identity()}, calls))
    assert out["session_id"] == "sid-far" and out["peer_name"] == "group-em-92"
    assert out["box_id"] == "box-far" and out["remote"] is True and out["live"] is True
    assert [c[0] for c in calls] == ["far-host"] and "groupem.standing" in calls[0][1]


def test_who_fleet_is_none_when_no_far_box_names_a_live_holder(repo_root, record_dir, far_home) -> None:
    _register_far("box-a", "host-a")
    _register_far("box-b", "host-b")
    _register_far("box-c", "host-c")
    runner = _far_runner({"host-a": None, "host-b": _identity("ended"), "host-c": _identity("vacant")}, [])
    assert nomination.who_fleet(repo_root, record_dir, runner) is None


def test_who_fleet_with_no_registered_far_box_is_none_and_spawns_nothing(
    repo_root, record_dir, far_home
) -> None:
    calls: list = []
    assert nomination.who_fleet(repo_root, record_dir, _far_runner({}, calls)) is None
    assert calls == []


def test_who_fleet_reads_every_box_and_the_lowest_live_box_id_wins(repo_root, record_dir, far_home) -> None:
    _register_far("box-b", "host-b")
    _register_far("box-a", "host-a")
    _register_far("box-dead", "host-dead")
    calls: list = []
    runner = _far_runner(
        {"host-a": _identity(sid="sid-a"), "host-b": _identity(sid="sid-b"), "host-dead": None}, calls
    )
    out = nomination.who_fleet(repo_root, record_dir, runner, timeout=3.0)
    assert out["box_id"] == "box-a" and out["session_id"] == "sid-a"
    assert sorted(c[0] for c in calls) == ["host-a", "host-b", "host-dead"]
    assert {c[2] for c in calls} == {3.0}


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch):
    """This box is `box-me`; the roster snapshot is read at `_NOW`; any spawn fails the test."""
    import subprocess

    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda *a, **k: "box-me")

    def spawned(*a, **k):
        pytest.fail("a claim must read roster snapshot files, never spawn or ssh")

    monkeypatch.setattr(subprocess, "run", spawned)
    monkeypatch.setattr(subprocess, "Popen", spawned)


def _network_claim(repo_root, record_dir, sid, **kw):
    return nomination.claim(repo_root, sid, directory=record_dir, now=_NOW, **kw)


def _status_pending_for(monkeypatch, sid: str) -> None:
    monkeypatch.setattr(
        nomination, "entry_status",
        lambda record, *a, **k: {"status": "pending" if record.get("session_id") == sid else "verified"},
    )


def test_claim_displaces_a_remote_holder_reading_the_snapshot_on_every_claim(
    repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_registry_name(monkeypatch)
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out["claimed"] is True and out["already_held"] is False
    assert out["displaced_holder"] == "sid-remote" and out["displaced_holder_live"] is True
    assert out["displaced"]["box_id"] == "box-win" and out["displaced"]["session_id"] == "sid-remote"
    assert out["displaced"]["live"] is True and out["displaced_others"] == []
    assert out["replaced_holder"] is None
    on_disk = nomination.read_record(repo_root, record_dir)
    assert (on_disk["box_id"], on_disk["displaced_holder_box_id"]) == ("box-me", "box-win")
    assert nomination.box_holder(record_dir, _NOW)["session_id"] == "sid-new"


def test_claim_names_the_remote_and_lists_a_live_local_holder_in_others(
    tmp_path: Path, repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other-repo"
    other.mkdir()
    _stub_live(monkeypatch, True, "live")
    nomination.claim(str(other), "sid-local", peer_name="gem-local", directory=record_dir)
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])

    out = _network_claim(repo_root, record_dir, "sid-new")

    assert out["displaced"]["session_id"] == "sid-remote"
    assert out["displaced"]["box_id"] == "box-win"
    (local,) = out["displaced_others"]
    assert set(local) == set(out["displaced"])
    assert (local["box_id"], local["session_id"], local["live"]) == ("box-me", "sid-local", True)
    assert local["peer_name"] == "gem-local"


def test_claim_over_a_live_local_holder_alone_has_no_others(
    repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_live(monkeypatch, True, "live")
    nomination.claim(repo_root, "sid-local", directory=record_dir)
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out["displaced"]["box_id"] == "box-me" and out["displaced"]["session_id"] == "sid-local"
    assert out["displaced_others"] == [] and out["displaced_holder_live"] is True


def test_claim_over_a_dead_local_holder_and_a_live_remote_owes_the_dead_one_nothing(
    tmp_path: Path, repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other-repo"
    other.mkdir()
    _stub_live(monkeypatch, False, "pid_not_running")
    nomination.claim(str(other), "sid-dead", directory=record_dir)
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out["displaced"]["session_id"] == "sid-remote" and out["displaced_others"] == []


def test_claim_over_a_positively_dead_holder_fills_replaced_without_an_ack(
    repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_live(monkeypatch, True, "live")
    nomination.claim(repo_root, "sid-dead", directory=record_dir)
    _stub_live(monkeypatch, False, "pid_not_running")
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out["claimed"] is True and out["displaced_holder_live"] is False
    assert out["replaced_holder"]["session_id"] == "sid-dead"
    assert out["replaced_holder"]["live_reason"] == "pid_not_running"
    assert out["displaced_others"] == []


def test_claim_same_holder_reentry_refreshes_and_still_displaces_a_remote(
    repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_live(monkeypatch, True, "live")
    nomination.claim(repo_root, "sid-us", directory=record_dir)
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])
    out = _network_claim(repo_root, record_dir, "sid-us")
    assert out["claimed"] is True and out["already_held"] is True
    assert out["displaced"]["session_id"] == "sid-remote" and out["displaced_others"] == []
    assert nomination.read_record(repo_root, record_dir)["session_id"] == "sid-us"


def test_claim_over_an_empty_standing_reports_no_displacement(repo_root, record_dir, network) -> None:
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out == {
        "claimed": True, "holder": "sid-new", "already_held": False,
        "superseded_incumbent": None, "replaced_holder": None,
    }


def test_claim_never_displaces_this_boxs_own_roster_or_a_teammate_name(
    repo_root, record_dir, network
) -> None:
    _publish(record_dir, "box-me", [_gem_row("sid-self-box", "group-em-01")])
    _publish(record_dir, "box-win", [_gem_row("sid-asst", "group-em-assistant")])
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert "displaced" not in out and out["claimed"] is True


@pytest.mark.parametrize("remote", [True, False], ids=["remote-incumbent", "local-incumbent"])
def test_pending_evidence_leaves_every_standing_record_intact(
    tmp_path: Path, repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch, remote
) -> None:
    _stub_live(monkeypatch, True, "live")
    nomination.claim(repo_root, "sid-held", directory=record_dir)
    if remote:
        _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])
    before = {p: p.read_bytes() for p in record_dir.rglob("*.json") if "remote-roster" not in str(p)}
    _status_pending_for(monkeypatch, "sid-new")

    out = _network_claim(repo_root, record_dir, "sid-new")

    assert out["claimed"] is False and out["entry_status"] == "pending"
    assert out["holder"] == ("sid-remote" if remote else "sid-held")
    assert "displaced" not in out
    assert before == {p: p.read_bytes() for p in before}
    assert nomination.box_holder(record_dir, _NOW)["session_id"] == "sid-held"


def test_pending_evidence_with_no_incumbent_is_written_and_later_verifies(
    repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _status_pending_for(monkeypatch, "sid-new")
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out["claimed"] is True
    assert nomination.read_record(repo_root, record_dir)["session_id"] == "sid-new"
    assert nomination.read_authoritative(repo_root, record_dir, _NOW) is None
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})
    assert nomination.read_authoritative(repo_root, record_dir, _NOW)["session_id"] == "sid-new"


def test_rejected_evidence_raises_and_leaves_every_standing_record_intact(
    repo_root, record_dir, network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_live(monkeypatch, True, "live")
    nomination.claim(repo_root, "sid-held", directory=record_dir)
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])
    before = {p: p.read_bytes() for p in record_dir.rglob("*.json")}
    monkeypatch.setattr(
        nomination, "entry_status",
        lambda record, *a, **k: (
            {"status": "rejected", "reason": "not-interactive"}
            if record.get("session_id") == "sid-new" else {"status": "verified"}
        ),
    )
    with pytest.raises(nomination.NotHumanEnteredError, match="not-interactive"):
        _network_claim(repo_root, record_dir, "sid-new")
    assert before == {p: p.read_bytes() for p in before}


def test_a_claim_for_another_box_names_the_displaced_box_on_disk_and_in_the_result(
    repo_root, record_dir, network
) -> None:
    _publish(record_dir, "box-a", [_gem_row("sid-a", "group-em-01")])
    out = _network_claim(repo_root, record_dir, "sid-new")
    assert out["displaced"]["box_id"] == "box-a"
    assert nomination.who(repo_root, record_dir)["displaced_holder_box_id"] == "box-a"


def _codex_row(provider: str = "codex") -> dict:
    """A birth-verified host binding row as `host_session_registry.lookup` returns it."""
    return {"provider": provider, "pid": 1, "start_epoch": 1.0}


def test_a_live_codex_holder_reads_live_on_every_call_though_the_snapshot_reads_it_absent(
    repo_root, record_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.session import host_session_registry

    nomination.claim(repo_root, "sid-codex", directory=record_dir)
    monkeypatch.setattr(nomination, "session_live", lambda sid: False)
    monkeypatch.setattr(_liveness, "_cached_registry_lookup", lambda sid: None)
    monkeypatch.setattr(host_session_registry, "is_ended", lambda sid, directory=None: False)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid, directory=None: _codex_row())
    answers = [nomination.box_holder(record_dir) for _ in range(3)]
    assert [(a["session_id"], a["live"], a["live_reason"]) for a in answers] == [("sid-codex", True, "live")] * 3


@pytest.mark.parametrize("row,ended", [(None, False), (_codex_row("agy"), False), (_codex_row(), True)])
def test_a_codex_host_binding_that_is_absent_ended_or_not_codex_does_not_read_live(
    repo_root, record_dir, monkeypatch: pytest.MonkeyPatch, row, ended
) -> None:
    from coordinator_core.session import host_session_registry

    nomination.claim(repo_root, "sid-codex", directory=record_dir)
    monkeypatch.setattr(nomination, "session_live", lambda sid: False)
    monkeypatch.setattr(_liveness, "_cached_registry_lookup", lambda sid: None)
    monkeypatch.setattr(host_session_registry, "is_ended", lambda sid, directory=None: ended)
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid, directory=None: row)
    assert nomination.box_holder(record_dir)["live"] is False


def _challenger_verdict(status: str):
    """Verdict stub: the challenger's record resolves to `status`, every other record verifies."""
    return lambda record, *a, **k: {"status": status if record.get("session_id") == "sid-challenger" else "verified"}


def test_home_start_displaces_live_incumbent_while_pending(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-incumbent", directory=record_dir)
    monkeypatch.setattr(nomination, "session_live", lambda sid: True)
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: None)
    monkeypatch.setattr(nomination, "entry_status", _challenger_verdict("pending"))

    result = _REAL_CLAIM(repo_root, "sid-challenger", directory=record_dir, entry_kind="home-start")

    assert result["claimed"] is True
    assert result["holder"] == "sid-challenger"
    assert result["displaced_holder"] == "sid-incumbent"
    on_disk = nomination.read_record(repo_root, record_dir)
    assert on_disk["session_id"] == "sid-challenger"
    assert on_disk["displaced_holder"] == "sid-incumbent"
    assert on_disk["entry_evidence"]["kind"] == "home-start"


def test_home_start_refuted_displaces_nobody(repo_root, record_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    nomination.claim(repo_root, "sid-incumbent", directory=record_dir)
    monkeypatch.setattr(nomination, "session_live", lambda sid: True)
    monkeypatch.setattr(nomination.human_entry, "home_start_refusal", lambda sid: None)
    monkeypatch.setattr(nomination, "entry_status", _challenger_verdict("rejected"))
    before = nomination.read_record(repo_root, record_dir)

    with pytest.raises(nomination.NotHumanEnteredError):
        _REAL_CLAIM(repo_root, "sid-challenger", directory=record_dir, entry_kind="home-start")

    assert nomination.read_record(repo_root, record_dir) == before


_HOLDER_SID = "2e74d0fc-3a1a-409c-8c6d-c411248f58cd"


@pytest.fixture
def fleet_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """This box is `box-me`; the fleet is read at `_NOW`; any spawn fails the test."""
    import subprocess

    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda home=None: "box-me")

    def spawned(*a, **k):
        pytest.fail("identify must read files, never spawn or ssh")

    monkeypatch.setattr(subprocess, "run", spawned)
    monkeypatch.setattr(subprocess, "Popen", spawned)


def _session_row(registry: Path, stem: str, **fields) -> None:
    row = {"sessionId": _HOLDER_SID, "name": "group-em-d1.machine-a-lan", "status": "busy", **fields}
    (registry / f"{stem}.json").write_text(json.dumps(row), encoding="utf-8")


def _own_row(registry: Path, **fields) -> None:
    _session_row(registry, "own", **{
        "unimatrixRemote": "example-operator@machine-a-lan", "unimatrixBox": "machine-a",
        "unimatrixFarName": "group-em-d1", "unimatrixSenderRole": "group-em",
        "unimatrixFarSeen": int((_NOW - 5) * 1000), **fields,
    })


def _relay_row(registry: Path, stem: str, box: str, **fields) -> None:
    _session_row(registry, stem, **{
        "name": f"group-em-d1.{box}", "unimatrixMirror": True, "unimatrixBox": box,
        "unimatrixFarLiveAt": _NOW - 5, **fields,
    })


def _identify_at_now(repo_root, record_dir) -> dict:
    return nomination.identify(repo_root, record_dir, now=_NOW)


def test_identify_names_the_group_em_on_another_box_from_its_own_row(
    repo_root, record_dir, fleet_box, _own_session_registry
) -> None:
    _own_row(_own_session_registry)
    _relay_row(_own_session_registry, "relay-a", "gipsy")
    _relay_row(_own_session_registry, "relay-b", "machine-b")
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "live" and out["source"] == "fleet" and out["repo_record"] == "absent"
    assert out["holder"] == {"session_id": _HOLDER_SID, "name": "group-em-d1.machine-a-lan", "box_id": "machine-a"}
    assert "group-em-d1.machine-a-lan on machine-a" in out["line"] and "not verified" in out["line"]
    assert "gipsy" not in out["line"] and "machine-b" not in out["line"]


def test_identify_with_only_relay_copies_names_the_holder_and_no_box(
    repo_root, record_dir, fleet_box, _own_session_registry
) -> None:
    _relay_row(_own_session_registry, "relay-a", "gipsy")
    _relay_row(_own_session_registry, "relay-b", "machine-b")
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "live" and out["source"] == "fleet"
    assert out["holder"]["session_id"] == _HOLDER_SID and out["holder"]["box_id"] is None
    assert "box is not known" in out["line"] and "gipsy" not in out["line"]


def test_identify_names_the_group_em_a_box_snapshot_shows(repo_root, record_dir, fleet_box) -> None:
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56"), _gem_row("sid-peer", "coordinator-content-repo-em")])
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "live" and out["source"] == "fleet"
    assert out["holder"] == {"session_id": "sid-remote", "name": "group-em-56", "box_id": "box-win"}
    assert "group-em-56 on box-win" in out["line"]


@pytest.mark.parametrize(
    "fields",
    [
        {"unimatrixFarSeen": int((_NOW - 600) * 1000)},
        {"status": "ended"},
        {"unimatrixSenderRole": "none"},
        {"name": "group-em-assistant.machine-a-lan", "unimatrixFarName": "group-em-assistant"},
        {"name": "worker-group-em-1.machine-a-lan", "unimatrixFarName": "worker-group-em-1", "unimatrixSenderRole": "x"},
    ],
)
def test_identify_ignores_stale_ended_teammate_and_non_seat_rows(
    repo_root, record_dir, fleet_box, _own_session_registry, fields
) -> None:
    _own_row(_own_session_registry, **fields)
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "vacant" and out["line"] is None


def test_identify_never_names_a_session_running_here_as_a_holder_elsewhere(
    repo_root, record_dir, fleet_box, _own_session_registry
) -> None:
    _session_row(_own_session_registry, "local", name="group-em-d1")
    _relay_row(_own_session_registry, "relay-a", "gipsy")
    _publish(record_dir, "box-win", [_gem_row(_HOLDER_SID, "group-em-d1")])
    assert _identify_at_now(repo_root, record_dir)["state"] == "vacant"


def test_identify_is_unknown_when_a_known_box_has_no_current_snapshot(
    repo_root, record_dir, fleet_box
) -> None:
    _publish(record_dir, "box-old", [], fetched_at=_NOW - 10_000)
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "unknown" and out["holder"] is None and "could not be read" in out["line"]
    _publish(record_dir, "box-old", [], fetched_at=_NOW)
    assert _identify_at_now(repo_root, record_dir)["state"] == "vacant"


def test_identify_is_unknown_when_a_registered_box_was_never_read(
    repo_root, record_dir, fleet_box, far_home
) -> None:
    _register_far("box-far", "far-host")
    far_dir = far_home / "state" / "group-em"
    assert nomination.identify(repo_root, far_dir, now=_NOW)["state"] == "unknown"


def test_identify_is_unknown_when_the_fleet_read_fails(
    repo_root, record_dir, fleet_box, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*a, **k):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(nomination.remote_roster, "read_snapshot", broken)
    assert _identify_at_now(repo_root, record_dir)["state"] == "unknown"


def test_identify_ended_record_says_nobody_holds_it_only_when_the_fleet_was_read(
    repo_root, record_dir, fleet_box, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_registry_name(monkeypatch)
    nomination.claim(repo_root, "sid-h", peer_name="gem-1", directory=record_dir)
    _stub_live(monkeypatch, False, "pid_not_running")
    assert "nobody holds it" in _identify_at_now(repo_root, record_dir)["line"]
    _publish(record_dir, "box-old", [], fetched_at=_NOW - 10_000)
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "ended" and "nobody holds" not in out["line"] and "could not be read" in out["line"]
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-56")])
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "live" and out["holder"]["box_id"] == "box-win"


def test_identify_fleet_line_fits_the_doe_head_leg_budget(repo_root, record_dir, fleet_box) -> None:
    name = "n" * 64
    _publish(record_dir, "box-win", [_gem_row("sid-remote", "group-em-" + name[:55])])
    line = _identify_at_now(repo_root, record_dir)["line"]
    assert name[:20] in line and len(line.encode("utf-8")) <= 250


def test_identify_reads_hundreds_of_session_files_inside_the_time_bar(
    repo_root, record_dir, fleet_box, _own_session_registry
) -> None:
    import time

    for n in range(440):
        (_own_session_registry / f"s{n}.json").write_text(
            json.dumps({"sessionId": f"sid-{n}", "name": f"worker-{n}", "status": "busy", "cwd": "/x" * 40}),
            encoding="utf-8",
        )
    _own_row(_own_session_registry)
    started = time.perf_counter()
    out = _identify_at_now(repo_root, record_dir)
    assert out["state"] == "live" and time.perf_counter() - started < 0.5


@pytest.mark.parametrize("entry_status", ["relayed", "verified"])
def test_who_fleet_never_records_a_third_boxs_holder_as_the_asked_boxs(
    repo_root, record_dir, far_home, entry_status
) -> None:
    _register_far("box-far", "far-host")
    relayed = _identity(source="fleet", entry_status=entry_status)
    relayed["holder"]["box_id"] = "box-third"
    assert nomination.who_fleet(repo_root, record_dir, _far_runner({"far-host": relayed}, [])) is None


def test_a_cloud_session_cannot_claim(repo_root, record_dir, monkeypatch) -> None:
    monkeypatch.setenv("UNIMATRIX_CLOUD_DOOR_URL", "https://door.example")
    with pytest.raises(nomination.NotHumanEnteredError):
        nomination.claim(repo_root, "sid-cloud", directory=record_dir)
    assert nomination.read_record(repo_root, record_dir) is None
