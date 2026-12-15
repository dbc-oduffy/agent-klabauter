"""Tests for the registry audit's non_em_rows and holder_flips fields."""
import importlib.util
import json
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

_spec = importlib.util.spec_from_file_location("unimatrix_registry_audit_roles", BIN_DIR / "unimatrix-registry-audit.py")
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)


def _peers(tmp_path, rows):
    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"peers": rows}), encoding="utf-8")
    return path


def test_roleless_child_row_counts_as_non_em(tmp_path):
    path = _peers(tmp_path, [{"name": "em-1", "role": "em"}, {"name": "kid", "vendor": "codex", "agent_id": "a1"}])
    out = audit.audit_peer_roles(path)
    assert out["non_em_rows"] == 1 and out["non_em_names"] == ["kid"]


def test_explicit_non_em_role_counts_and_em_does_not(tmp_path):
    path = _peers(tmp_path, [{"name": "w", "role": "worker"}, {"name": "e", "role": "em"}, {"name": "legacy"}])
    out = audit.audit_peer_roles(path)
    assert out["non_em_rows"] == 1 and out["roleless_rows"] == 1 and out["peer_rows"] == 3


def test_missing_peers_file_is_zero(tmp_path):
    assert audit.audit_peer_roles(tmp_path / "none.json")["non_em_rows"] == 0


def test_holder_flips_counted_per_face(tmp_path):
    log = tmp_path / "router.log"
    lines = ["12:00:01 holder-gone face-a", "12:00:02 registered face-a"] * 5 + ["12:00:03 holder-gone face-b"]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = audit.audit_holder_flips(log)
    assert out["holder_flips"] == {"face-a": 5, "face-b": 1} and out["holder_flips_total"] == 6


def test_run_audit_carries_both_fields(tmp_path):
    peers = _peers(tmp_path, [{"name": "kid", "parent_session_id": "p"}])
    log = tmp_path / "router.log"
    log.write_text("12:00:01 holder-gone f\n", encoding="utf-8")
    result = audit.run_audit(tmp_path, 0, peers, log)
    assert result["non_em_rows"] == 1 and result["holder_flips"] == {"f": 1}
