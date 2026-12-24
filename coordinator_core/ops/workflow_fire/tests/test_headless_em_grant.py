import json

import pytest

from coordinator_core.ops.workflow_fire import headless_em_grant as g


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(g.SETTINGS_HOME_KEY, str(tmp_path / "settings"))
    return tmp_path / "settings"


@pytest.mark.parametrize("family", g.HEADLESS_EM_FAMILIES)
def test_matching_token_verifies(family):
    token = g.write_headless_em_grant("sess-1", family)
    env = {g.HEADLESS_EM_TOKEN_ENV: token}
    assert g.headless_em_grant_matches(env, "sess-1")
    assert g.headless_em_grant_matches(env, "sess-1", family)


def test_muse_and_mistral_are_headless_em_families():
    assert {"muse", "mistral"} <= set(g.HEADLESS_EM_FAMILIES)


def test_family_mismatch_fails():
    token = g.write_headless_em_grant("sess-1", "codex")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "sess-1", "grok")


def test_wrong_token_other_session_absent_and_empty_fail():
    token = g.write_headless_em_grant("sess-1", "codex")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: "x" * 64}, "sess-1")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "sess-2")
    assert not g.headless_em_grant_matches({}, "sess-1")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: ""}, "sess-1")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "")
    assert not g.headless_em_grant_matches(None, "sess-1")


def test_unrelated_env_flags_never_verify():
    g.write_headless_em_grant("sess-1", "codex")
    env = {"COORDINATOR_AGENT_ROLE": "em", "COORDINATOR_AGENT_VENDOR": "codex"}
    assert not g.headless_em_grant_matches(env, "sess-1")


def test_unknown_family_and_blank_session_refused_by_writer():
    with pytest.raises(g.HeadlessEmGrantError):
        g.write_headless_em_grant("sess-1", "gemini")
    with pytest.raises(g.HeadlessEmGrantError):
        g.write_headless_em_grant("  ", "codex")


def test_grant_stores_digest_not_token(home):
    token = g.write_headless_em_grant("sess-1", "agy")
    path = g.grant_path("sess-1")
    assert path.is_relative_to(home)
    text = path.read_text(encoding="utf-8")
    assert token not in text
    assert json.loads(text)["token_sha256"] == g.token_digest(token)


def test_tampered_family_in_grant_fails(home):
    token = g.write_headless_em_grant("sess-1", "codex")
    path = g.grant_path("sess-1")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["family"] = "claude"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "sess-1")


def test_malformed_grant_file_fails(home):
    token = g.write_headless_em_grant("sess-1", "codex")
    g.grant_path("sess-1").write_text("{not json", encoding="utf-8")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "sess-1")


def test_regrant_replaces_earlier_token():
    first = g.write_headless_em_grant("sess-1", "codex")
    second = g.write_headless_em_grant("sess-1", "codex")
    assert not g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: first}, "sess-1")
    assert g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: second}, "sess-1")


MUSE_SID = "5a1c0de2-1111-4222-8333-444455556666"


def _observe_muse_child(env):
    import os
    import psutil

    child = psutil.Process(os.getpid())
    assert g.start_muse_granted_child(env, lambda: child) is child
    return {"host_pid": child.pid, "host_start_time": child.create_time()}


def test_muse_startup_missing_grant_does_not_retry_failed_start():
    env = {"COORDINATOR_SESSION_ID": "missing", g.HEADLESS_EM_TOKEN_ENV: "unused"}
    attempts = []

    def start():
        attempts.append(1)
        raise OSError("failed once")

    with pytest.raises(OSError, match="failed once"):
        g.start_muse_granted_child(env, start)
    assert attempts == [1]


def test_muse_startup_lock_is_specific_to_muse(monkeypatch):
    lock, locked = g._grant_lock, []
    monkeypatch.setattr(g, "_grant_lock", lambda path: locked.append(path) or lock(path))
    for family in g.HEADLESS_EM_FAMILIES:
        token = g.write_headless_em_grant("same", family)
        assert g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "same", family)
    assert locked == [g.grant_path("same")]


def test_muse_startup_late_bind_cannot_overwrite_another_family():
    import os
    import psutil

    sid = "launcher"
    token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token}
    replacement = {}

    def replace_during_spawn():
        replacement[g.HEADLESS_EM_TOKEN_ENV] = g.write_headless_em_grant(sid, "codex")
        return psutil.Process(os.getpid())

    child = g.start_muse_granted_child(env, replace_during_spawn)
    assert g.headless_em_grant_matches(replacement, sid, "codex")
    assert not g.claim_muse_startup_card(env, MUSE_SID, host_pid=child.pid, host_start_time=child.create_time())


@pytest.mark.parametrize("stamp", [None, False, 0, -1, "now", float("inf"), float("nan"), "tamper"])
def test_muse_startup_timestamp_must_be_fresh_and_bound(stamp):
    sid = "launcher"
    token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token}
    witness = _observe_muse_child(env)
    path = g.grant_path(sid)
    record = json.loads(path.read_bytes())
    if stamp is None:
        record.pop("muse_issued_ns", None)
    else:
        record["muse_issued_ns"] = (record.get("muse_issued_ns", 1) - 1) if stamp == "tamper" else stamp
    path.write_text(json.dumps(record), encoding="utf-8")
    assert not g.claim_muse_startup_card(env, MUSE_SID, **witness)
    assert g.headless_em_grant_matches(env, sid, "muse")


@pytest.mark.parametrize("offset,expected", [(-1, True), (0, False), (1, False)])
def test_muse_startup_expiry_is_inclusive_and_does_not_reopen_after_clock_rollback(monkeypatch, offset, expected):
    now = 1_750_000_000_000_000_000
    monkeypatch.setattr(g, "_now_ns", lambda: now)
    sid = "launcher"
    token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token}
    witness = _observe_muse_child(env)
    issued = now
    now += g._MUSE_STARTUP_TTL_NS + offset
    assert g.claim_muse_startup_card(env, MUSE_SID, **witness) is expected
    assert not g.grant_path(sid).with_suffix(".muse-startup").exists()
    now = issued
    assert not g.claim_muse_startup_card(env, MUSE_SID, **_observe_muse_child(env))
    assert g.headless_em_grant_matches(env, sid, "muse")


def test_muse_startup_expired_marker_unlink_failure_cannot_reopen_permission(monkeypatch):
    from pathlib import Path

    now = 1_750_000_000_000_000_000
    monkeypatch.setattr(g, "_now_ns", lambda: now)
    token = g.write_headless_em_grant("s", "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": "s", g.HEADLESS_EM_TOKEN_ENV: token}
    witness = _observe_muse_child(env)
    path = g.grant_path("s").with_suffix(".muse-startup")
    unlink = Path.unlink

    def refuse_marker(self, *args, **kwargs):
        if self == path:
            raise PermissionError()
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_marker)
    now += g._MUSE_STARTUP_TTL_NS
    assert not g.claim_muse_startup_card(env, MUSE_SID, **witness)
    now -= g._MUSE_STARTUP_TTL_NS
    assert path.exists() and not g.claim_muse_startup_card(env, MUSE_SID, **witness)


def test_muse_startup_reissue_retires_only_this_sessions_legacy_claims():
    g.write_headless_em_grant("s", "muse", muse_session_id=MUSE_SID)
    first = g.grant_path("s")
    legacy = first.with_suffix("." + "a" * 64 + ".muse-startup")
    older = first.with_suffix("." + "b" * 64 + ".muse-startup")
    other = g.grant_path("other").with_suffix("." + "a" * 64 + ".muse-startup")
    unrelated = first.with_suffix(".note.muse-startup")
    for f in (legacy, older, other, unrelated):
        f.touch()
    token = g.write_headless_em_grant("s", "muse", muse_session_id=MUSE_SID)
    assert not legacy.exists() and not older.exists()
    assert other.exists() and unrelated.exists()
    env = {"COORDINATOR_SESSION_ID": "s", g.HEADLESS_EM_TOKEN_ENV: token}
    assert g.claim_muse_startup_card(env, MUSE_SID, **_observe_muse_child(env))
    assert not g.claim_muse_startup_card(env, MUSE_SID, **_observe_muse_child(env))


@pytest.mark.parametrize("failure", ["start", "birth", "publish"])
def test_muse_startup_failed_attempt_cannot_donate_its_grant(monkeypatch, failure):
    import os
    import psutil

    native = psutil.Process(os.getpid())
    token = g.write_headless_em_grant("s", "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": "s", g.HEADLESS_EM_TOKEN_ENV: token}
    attempts = []

    def start():
        attempts.append(native.pid)
        if failure == "start":
            raise OSError("failed once")
        return native

    def fail(*args):
        raise PermissionError()

    with monkeypatch.context() as patch:
        if failure == "start":
            with pytest.raises(OSError, match="failed once"):
                g.start_muse_granted_child(env, start)
        else:
            patch.setattr(psutil if failure == "birth" else g,
                          "Process" if failure == "birth" else "_store_grant", fail)
            assert g.start_muse_granted_child(env, start) is native
    assert attempts == [native.pid]
    assert not g.claim_muse_startup_card(env, MUSE_SID, **_observe_muse_child(env))
    assert g.headless_em_grant_matches(env, "s", "muse")


def test_muse_startup_claim_is_bound_and_preserves_authority():
    sid = "launcher"
    token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token}
    witness = _observe_muse_child(env)
    original_record = g.grant_path(sid).read_bytes()
    assert not g.claim_muse_startup_card(env, "00000000-0000-4000-8000-000000000001", **witness)
    for marker in ("1", "muse", "code-reviewer", "executor"):
        assert not g.claim_muse_startup_card(dict(env, COORDINATOR_AGENT_WORKER=marker), MUSE_SID, **witness)
    assert not g.claim_muse_startup_card(env, MUSE_SID, **{**witness, "host_pid": witness["host_pid"] + 1})
    assert not g.claim_muse_startup_card(env, MUSE_SID, **{**witness, "host_start_time": witness["host_start_time"] + 1})
    assert g.claim_muse_startup_card(env, MUSE_SID, **witness)
    assert not g.claim_muse_startup_card(env, MUSE_SID, **witness)
    assert g.headless_em_grant_matches(env, sid, "muse")
    assert g.grant_path(sid).read_bytes() == original_record
    new_token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    assert not g.claim_muse_startup_card(env, MUSE_SID, **witness)
    new_env = dict(env, **{g.HEADLESS_EM_TOKEN_ENV: new_token})
    assert not g.claim_muse_startup_card(new_env, MUSE_SID, **witness)
    assert g.claim_muse_startup_card(new_env, MUSE_SID, **_observe_muse_child(new_env))


def test_muse_startup_parallel_claims_have_one_winner():
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context

    sid = "launcher"
    token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token}
    witness = _observe_muse_child(env)
    with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as pool:
        results = [pool.submit(g.claim_muse_startup_card, env, MUSE_SID, **witness) for _ in range(4)]
        assert sum(future.result() for future in results) == 1
    assert g.headless_em_grant_matches(env, sid, "muse")


def test_muse_foreign_live_process_cannot_claim_before_bound_child(home):
    import os
    import subprocess
    import sys
    import psutil

    sid = "launcher"
    token = g.write_headless_em_grant(sid, "muse", muse_session_id=MUSE_SID)
    env = {"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token, g.SETTINGS_HOME_KEY: str(home)}
    child_env = {**env, **{key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}}
    command = [sys.executable, "-c", "import sys; sys.stdin.read()", "--session-id", MUSE_SID]

    def start():
        return subprocess.Popen(command, env=child_env, stdin=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    with start() as foreign, g.start_muse_granted_child(env, start) as legitimate:
        try:
            foreign_process = psutil.Process(foreign.pid)
            legitimate_process = psutil.Process(legitimate.pid)
            assert foreign.poll() is None and legitimate.poll() is None
            assert g.start_muse_granted_child(env, lambda: foreign) is foreign
            assert not g.claim_muse_startup_card(env, MUSE_SID, host_pid=foreign.pid,
                                                 host_start_time=foreign_process.create_time())
            assert g.claim_muse_startup_card(env, MUSE_SID, host_pid=legitimate.pid,
                                             host_start_time=legitimate_process.create_time())
        finally:
            foreign.stdin.close()
            legitimate.stdin.close()


@pytest.mark.parametrize("record_change", ["missing", "malformed", "foreign", "legacy", "non_ascii"])
def test_muse_startup_claim_invalid_grants_are_silent(record_change):
    sid = "launcher"
    family = "codex" if record_change == "foreign" else "muse"
    token = g.write_headless_em_grant(sid, family, muse_session_id=MUSE_SID if family == "muse" and record_change != "legacy" else None)
    path = g.grant_path(sid)
    if record_change == "missing":
        path.unlink()
    elif record_change == "malformed":
        path.write_text("{", encoding="utf-8")
    elif record_change == "non_ascii":
        record = json.loads(path.read_text(encoding="utf-8"))
        record["binding_sha256"] = "é"
        path.write_text(json.dumps(record), encoding="utf-8")
    assert not g.claim_muse_startup_card({"COORDINATOR_SESSION_ID": sid, g.HEADLESS_EM_TOKEN_ENV: token}, MUSE_SID,
                                         host_pid=1, host_start_time=1.0)


def test_unresolved_home_is_typed_refusal_naming_key(monkeypatch):
    monkeypatch.delenv(g.SETTINGS_HOME_KEY)

    def boom():
        raise RuntimeError("no home")

    monkeypatch.setattr(g.Path, "home", staticmethod(boom))
    with pytest.raises(g.HeadlessEmGrantError, match=g.SETTINGS_HOME_KEY):
        g.write_headless_em_grant("sess-1", "codex")


def test_launch_thread_requires_matching_live_registration(tmp_path, monkeypatch):
    import os
    import uuid
    import psutil
    from coordinator_core.session import host_session_registry

    sid = "launcher"
    thread = str(uuid.uuid4())
    other = str(uuid.uuid4())
    env = {g.HEADLESS_EM_TOKEN_ENV: g.write_headless_em_grant(sid, "codex"),
           "COORDINATOR_SESSION_ID": sid, "CODEX_THREAD_ID": thread}
    child = psutil.Process(os.getpid())
    row = dict(session_id=thread, role="em", provider="codex", pid=child.pid,
               start_epoch=int(child.create_time()), cwd=str(tmp_path))
    monkeypatch.setattr(host_session_registry, "lookup", lambda key: dict(row, session_id=key))
    assert g.observe_codex_registration(env, thread, child.pid, str(tmp_path))
    assert g.registered_launch_thread(env, sid, str(tmp_path)) == thread
    assert not g.registered_launch_thread(dict(env, CODEX_THREAD_ID=other), sid, str(tmp_path))
    assert not g.registered_launch_thread(dict(env, COORDINATOR_AGENT_WORKER="1"), sid, str(tmp_path))
    assert not g.registered_launch_thread(env, sid, str(tmp_path.parent))
    row["start_epoch"] -= 1
    assert not g.registered_launch_thread(env, sid, str(tmp_path))
