"""Session-role classifier: per family an EM-shaped payload is `em`, a subagent-shaped one and an empty one are `agent`."""
import sqlite3
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))
from _unimatrix import session_role as sr  # noqa: E402

pytestmark = pytest.mark.complete

CONV_EM = "82e935ab-2417-4d91-af72-45c276295639"
CONV_CHILD = "180186b2-cea8-4c96-891e-a97c84d686a8"
CONV_NOROW = "11111111-2222-4333-8444-555555555555"


def _store(tmp_path, name, data, create_table=True):
    db = tmp_path / f"{name}.db"
    con = sqlite3.connect(db)
    if create_table:
        con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        if data is not None:
            con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (data,))
    con.commit()
    con.close()


@pytest.fixture
def agy_env(tmp_path):
    _store(tmp_path, CONV_EM, b"\x0a\x03model")
    _store(tmp_path, CONV_CHILD, b"\x0a\x10parent_cascade_id\x12\x04abcd")
    _store(tmp_path, CONV_NOROW, None)
    return {sr.AGY_CONVERSATIONS_ENV: str(tmp_path)}


CASES = [
    ("claude", {"session_id": "s1"}, {}, "em"),
    ("claude", {"session_id": "s1", "agent_id": "a9"}, {}, "agent"),
    ("claude", {"session_id": "s1"}, {"COORDINATOR_PARENT_SESSION_ID": "p1"}, "agent"),
    ("codex", {"session_id": "t1", "source": "cli"}, {}, "em"),
    ("codex", {"session_id": "t1", "source": "cli"}, {"COORDINATOR_AGENT_WORKER": "codex"}, "agent"),
    ("codex", {"session_id": "t1", "source": "cli"}, {"COORDINATOR_AGENT_WORKER": " 0 "}, "em"),
    ("codex", {"session_id": "t1", "source": "cli"}, {"COORDINATOR_AGENT_WORKER": "False"}, "em"),
    ("codex", {"session_id": "t1", "source": "cli"}, {"COORDINATOR_AGENT_WORKER": "NO"}, "em"),
    ("codex", {"session_id": "t1", "source": {"subagent": {"parent": "p"}}}, {}, "agent"),
    ("codex", {"session_id": "t1", "source": "exec"}, {}, "agent"),
    ("grok", {"session_id": "g1", "session_kind": "root"}, {}, "em"),
    ("grok", {"session_id": "g1", "session_kind": "subagent_fork"}, {}, "agent"),
    ("grok", {"session_id": "g1", "summary_readable": True}, {}, "em"),
    ("grok", {"session_id": "g1"}, {}, "agent"),
    ("grok", {"session_id": "g1", "session_kind": "subagent", "summary_readable": True}, {}, "agent"),
    ("grok", {"session_id": "g1", "session_kind": "root"}, {"COORDINATOR_PARENT_SESSION_ID": "p1"}, "agent"),
    ("grok", {"session_id": "g1"}, {}, "agent"),
    ("muse", {"session_id": "m1"}, {}, "em"),
    ("muse", {"session_id": "m1", "agent_id": "a1"}, {}, "agent"),
    ("muse", {"session_id": "m1", "parent_session_id": "p1"}, {}, "agent"),
    ("vibe", {"session_id": "v1"}, {}, "em"),
    ("vibe", {"session_id": "v1", "parent_session_id": "p1"}, {}, "agent"),
    ("vibe", {"session_id": "v1"}, {"COORDINATOR_AGENT_WORKER": "1"}, "agent"),
    ("vibe", {"session_id": "v1"}, {"COORDINATOR_AGENT_ROLE": "reviewer"}, "agent"),
    ("vibe", {"session_id": "v1"}, {"COORDINATOR_AGENT_ROLE": "em"}, "em"),
]


@pytest.mark.parametrize("family,payload,env,expected", CASES)
def test_family_payload_classifies(family, payload, env, expected):
    assert sr.classify(family, sr.evidence_for(family, payload, env)) == expected


@pytest.mark.parametrize("family,payload,env,expected", [
    ("agy", {"conversationId": CONV_EM}, {}, "em"),
    ("agy", {"conversationId": CONV_EM}, {"COORDINATOR_AGENT_WORKER": "agy"}, "agent"),
    ("agy", {"conversationId": CONV_CHILD}, {}, "agent"),
    ("agy", {"conversationId": CONV_NOROW}, {}, "agent"),
    ("agy", {"conversationId": "99999999-2222-4333-8444-555555555555"}, {}, "agent"),
    ("agy", {"conversationId": CONV_EM, "agentId": "x"}, {}, "agent"),
    ("agy", {}, {}, "agent"),
])
def test_agy_store_evidence_decides(agy_env, family, payload, env, expected):
    assert sr.classify(family, sr.evidence_for(family, payload, {**agy_env, **env})) == expected


def test_agy_child_at_sessionstart_with_no_gen_metadata_row_yet_is_not_enrolled(agy_env):
    """Conv 180186b2 evidence gap: installed hook == HEAD (no install drift), no store lock logged for it, and its
    first row now carries parent_cascade_id; so the SessionStart read saw an absent row, which the old
    is_subagent_conversation answered False (EM). An absent row is now `agent`."""
    ev = sr.evidence_for("agy", {"conversationId": CONV_NOROW}, agy_env)
    assert ev == {"conversation_id": CONV_NOROW, "gen_metadata_readable": False}
    assert sr.classify("agy", ev) == "agent"


def test_agy_unreadable_store_is_not_proven_em(agy_env, tmp_path):
    (tmp_path / "bad.db").write_bytes(b"not a sqlite file")
    ev = sr.evidence_for("agy", {"conversationId": "bad"}, agy_env)
    assert ev["gen_metadata_readable"] is False
    assert sr.classify("agy", ev) == "agent"


def test_agy_missing_gen_metadata_table_is_agent(agy_env, tmp_path):
    _store(tmp_path, "notable", None, create_table=False)
    assert sr.classify("agy", sr.evidence_for("agy", {"conversationId": "notable"}, agy_env)) == "agent"


def test_agy_conversation_id_cannot_escape_the_store(agy_env):
    ev = sr.evidence_for("agy", {"conversationId": "../" + CONV_EM}, agy_env)
    assert ev["gen_metadata_readable"] is False


@pytest.mark.parametrize("family", sr.FAMILIES)
def test_empty_evidence_is_agent(family):
    assert sr.classify(family, {}) == "agent"
    assert sr.classify(family, sr.evidence_for(family, {}, {})) == "agent"


def test_unknown_family_and_bad_evidence_are_agent():
    assert sr.classify("gemini", {"session_id": "x"}) == "agent"
    assert sr.classify("claude", None) == "agent"


@pytest.mark.parametrize("family", sr.FAMILIES)
def test_child_mark_overrides_positive_evidence(family):
    positive = {"claude": {"session_id": "s"}, "codex": {"thread_id": "t", "thread_source": "cli"},
                "agy": {"conversation_id": CONV_EM, "gen_metadata_readable": True},
                "grok": {"session_id": "s", "session_kind": "root"}, "vibe": {"session_id": "s"},
                "muse": {"session_id": "s"}}[family]
    assert sr.classify(family, dict(positive)) == "em"
    for mark in ({"parent_session_id": "p"}, {"agent_id": "a"}, {"agent_worker": True}, {"parent_cascade_id": True}):
        assert sr.classify(family, {**positive, **mark}) == "agent"


def _summaries_db(db_path: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE conversation_summaries "
        "(conversation_id TEXT, workspace_uris TEXT, agent_name TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)"
    )
    con.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def test_agy_summaries_db_resolves_zero_row_em_and_workspace_cwd(tmp_path):
    import json

    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    _store(conv_dir, CONV_NOROW, None)
    workspace = (tmp_path / "repo").resolve()
    workspace.mkdir()
    _summaries_db(
        tmp_path / "conversation_summaries.db",
        [(CONV_NOROW, json.dumps([workspace.as_uri()]), "", "", 0)],
    )
    env = {sr.AGY_CONVERSATIONS_ENV: str(conv_dir)}
    assert sr.classify("agy", sr.evidence_for("agy", {"conversationId": CONV_NOROW}, env)) == "em"
    assert sr.agy_workspace_cwd(CONV_NOROW, env) == str(workspace)


@pytest.mark.parametrize(
    "parent_conv,depth,agent_name",
    [
        (CONV_EM, 0, ""),
        ("", 1, ""),
        ("", 0, "worker-relay"),
    ],
)
def test_agy_summaries_db_marks_zero_row_child_as_agent(tmp_path, parent_conv, depth, agent_name):
    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    _store(conv_dir, CONV_NOROW, None)
    _summaries_db(
        tmp_path / "conversation_summaries.db",
        [(CONV_NOROW, "[]", agent_name, parent_conv, depth)],
    )
    env = {sr.AGY_CONVERSATIONS_ENV: str(conv_dir)}
    assert sr.classify("agy", sr.evidence_for("agy", {"conversationId": CONV_NOROW}, env)) == "agent"
