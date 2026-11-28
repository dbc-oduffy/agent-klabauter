"""Replay the same installed send probe before and after a repair.

Run this file with --help for the offline prepare and verify commands. Prepare
reads session.peer_roster captures from both endpoint hosts and emits a challenge
plus argv for the EM to run from the origin session. Verify reads evidence
exported by both EMs and prints the last verified handoff. Each directed leg
has its own challenge. In the evidence, copy the message body without transport
wrapping and use the roster address corresponding to the observed peer.
"""

import argparse
import json
import math
import re
import secrets
import sys
import time
from pathlib import Path


STEPS = ("carrier_acceptance", "recipient_turn", "reply_address", "origin_receipt")
PER_SEND = ("child_spawns", "warm_reach_ms", "local_op_process_ms")
PER_SAMPLE = ("process_count", "cpu_seconds", "rss_bytes")


def _self_host(capture, peer):
    """A capture host attests only its resolved, unique self row."""
    rows = capture.get("result", capture)["rows"]
    selves = [row for row in rows if row.get("is_self") is True]
    if len(selves) == 1:
        row = selves[0]
        if (row.get("self_determination") == "resolved" and row.get("session_id") == peer["session"]
                and row.get("kind") == peer["kind"]):
            return [capture.get("capture_host"), row.get("host"), row.get("box")]
    return []


def roster_address(roster, peer, own_capture=None):
    """Return (address, failure) for the exact session and provider in this roster view."""
    rows = roster.get("result", roster)["rows"]
    matches = [row for row in rows if row.get("session_id") == peer["session"]]
    if not matches:
        return None, "session_omitted"
    if len(matches) != 1:
        return None, "session_ambiguous"
    row = matches[0]
    if row.get("kind") != peer["kind"]:
        return None, "provider_mismatch"
    if row.get("messaging_available") is not True:
        return None, "messaging_unavailable"
    address = row.get("address")
    if not address:
        return None, "address_unbound"
    if sum(peer.get("address") == address for peer in rows) != 1:
        return None, "address_ambiguous"
    sources = [row.get("host"), row.get("box"), *_self_host(roster, peer)]
    if own_capture is not None:
        sources.extend(_self_host(own_capture, peer))
    hosts = {value.strip().casefold() for value in sources if isinstance(value, str) and value.strip()}
    if len(hosts) > 1:
        return None, "host_conflict"
    if not hosts:
        return None, "host_unknown"
    if peer["host"].strip().casefold() not in hosts:
        return None, "host_mismatch"
    return address, None


def prepare(origin, recipient, origin_roster, recipient_roster, installs, seconds, now):
    """Pin a pair from opposite roster views and prepare its separate challenges."""
    if origin["session"] == recipient["session"]:
        raise ValueError("origin and recipient must be distinct sessions")
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("deadline must be a positive duration")
    origin_address, origin_failure = roster_address(recipient_roster, origin, origin_roster)
    recipient_address, recipient_failure = roster_address(origin_roster, recipient, recipient_roster)
    origin = {**origin, "address": origin_address}
    recipient = {**recipient, "address": recipient_address}
    challenge = {"origin": origin, "recipient": recipient, "installs": installs}
    missing = [peer for peer in (origin, recipient) if not peer["address"]]
    if missing:
        return {**challenge, "status": "blocked", "first_missing": "address_resolution",
                "route": "C3", "missing_addresses": missing,
                "address_failures": {side: failure for side, failure in
                                     (("origin", origin_failure), ("recipient", recipient_failure))
                                     if failure is not None}}
    for host in dict.fromkeys((origin["host"], recipient["host"])):
        install = installs.get(host, {})
        if (install.get("disabled") is not False
                or not re.fullmatch(r"[0-9a-f]{40}", install.get("revision", ""))
                or not all(install.get(gate) for gate in ("C6", "C7", "DR-605"))):
            return {**challenge, "status": "blocked", "first_missing": "installed_cutover",
                    "last_confirmed": "address_resolution", "host": host}
    client = Path(installs[origin["host"]]["send_client"])
    if not client.is_absolute() or client.name != "unimatrix-send.py":
        raise ValueError("send_client must be the absolute path of the installed unimatrix-send.py")
    nonces = {lane: secrets.token_hex(16) for lane in ("unimatrix", "native")}
    messages = {lane: (f"{lane.upper()}-CHALLENGE {nonce}\n"
                       f"Reply by the ordinary route with exactly {lane.upper()}-REPLY {nonce}")
                for lane, nonce in nonces.items()}
    return {**challenge, "status": "ready", "started": now, "deadline": now + seconds,
            "nonces": nonces, "messages": messages,
            "send_argv": [installs[origin["host"]]["python"], str(client), "--to",
                          recipient["address"], messages["unimatrix"]]}


def _verify_lane(challenge, lane, observations):
    """Require each handoff to be attested by its observing endpoint in order."""
    origin, recipient = challenge["origin"], challenge["recipient"]
    nonce = challenge["nonces"][lane]
    expected = (
        {"status": "accepted", "from": origin["address"], "to": recipient["address"]},
        {"direction": "incoming", "text": challenge["messages"][lane], "from": origin["address"]},
        {"to": origin["address"], "direction": "outgoing", "text": f"{lane.upper()}-REPLY {nonce}"},
        {"direction": "incoming", "text": f"{lane.upper()}-REPLY {nonce}", "from": recipient["address"]},
    )
    confirmed = "address_resolution"
    evidence = {}
    last_at = challenge["started"]
    for step, actor, fields in zip(STEPS, (origin, recipient, recipient, origin), expected):
        seen = observations.get(step, {})
        source = seen.get("source")
        at = seen.get("at")
        transcript = step != "carrier_acceptance"
        wrong_source = (not isinstance(source, str) or not source
                        or (transcript and seen.get("source_kind") != "transcript")
                        or (step == "origin_receipt"
                            and source in {evidence["recipient_turn"], evidence["reply_address"]}))
        blocked = seen.get("status") in {"blocked", "disabled", "held", "unavailable"}
        if (blocked or wrong_source or seen.get("host") != actor["host"]
                or seen.get("session") != actor["session"] or seen.get("nonce") != nonce
                or not isinstance(at, (int, float)) or not last_at <= at <= challenge["deadline"]
                or any(seen.get(key) != value for key, value in fields.items())):
            return {"status": "blocked" if blocked else "failed",
                    "last_confirmed": confirmed, "first_missing": step,
                    "host": actor["host"], "session": actor["session"], "nonce": nonce,
                    "observed": seen, "evidence": evidence,
                    "route": {"grok": "C1", "agy": "C2"}.get(recipient.get("kind"), "C3")}
        confirmed = step
        last_at = at
        evidence[step] = source
    return {"status": "passed", "last_confirmed": confirmed, "nonce": nonce, "evidence": evidence}


def verify(challenge, evidence):
    """Report each lane and keep missing performance observations explicit."""
    if challenge["status"] != "ready":
        return challenge
    performance = evidence.get("performance", {})
    hosts = {challenge[side]["host"] for side in ("origin", "recipient")}
    missing = []
    for host in sorted(hosts):
        samples = performance.get(host, {})
        windows = {"idle": (*PER_SAMPLE, "duration_seconds"),
                   "active": (*PER_SAMPLE, "duration_seconds", "message_count")}
        if host == challenge["origin"]["host"]:
            windows["send"] = PER_SEND
        for window, keys in windows.items():
            for key in keys:
                value = samples.get(window, {}).get(key)
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    missing.append(f"{host}.{window}.{key}")
    return {"origin": challenge["origin"], "recipient": challenge["recipient"],
            "installs": challenge["installs"],
            **{lane: _verify_lane(challenge, lane, evidence.get(lane, {}))
               for lane in ("unimatrix", "native")},
            "performance": performance, "missing_performance": missing}


def _read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("prepare")
    start.add_argument("pair", help="JSON with origin and recipient (host, session, kind), and installs "
                       "keyed by host (revision, disabled, C6, C7, DR-605 evidence references, "
                       "installed python and send_client paths)")
    start.add_argument("origin_roster", help="session.peer_roster JSON captured on the origin box; attach capture_host from that machine to attest its resolved self row")
    start.add_argument("recipient_roster", help="session.peer_roster JSON captured on the recipient box; attach capture_host from that machine to attest its resolved self row")
    start.add_argument("--seconds", type=float, required=True, help="deadline starting at preparation")
    check = commands.add_parser("verify")
    check.add_argument("challenge", help="JSON from prepare")
    check.add_argument("evidence", help="JSON with native and unimatrix objects keyed by handoff, "
                       "each with host, session, nonce, at (epoch seconds), and source (artifact ID); "
                       "transcripts require source_kind=transcript; see _verify_lane for event fields. "
                       "Provide performance per host under idle, active and origin send; see verify.")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        pair = _read_json(args.pair)
        result = prepare(pair["origin"], pair["recipient"], _read_json(args.origin_roster),
                         _read_json(args.recipient_roster), pair["installs"], args.seconds, time.time())
        success = result["status"] == "ready"
    else:
        result = verify(_read_json(args.challenge), _read_json(args.evidence))
        success = result.get("unimatrix", {}).get("status") == "passed"
    print(json.dumps(result, indent=2))
    return 0 if success else 1


def _calibration():
    origin = {"host": "local", "session": "sid-0", "kind": "codex", "address": "origin.local [o]"}
    recipient = {"host": "far", "session": "sid-1", "kind": "grok", "address": "recipient.far [r]"}
    challenge = {"status": "ready", "origin": origin, "recipient": recipient, "installs": {},
                 "started": 0, "deadline": 5, "nonces": {"unimatrix": "abc", "native": "xyz"},
                 "messages": {"unimatrix": "UNIMATRIX-CHALLENGE abc", "native": "NATIVE-CHALLENGE xyz"}}
    evidence = {}
    for lane, nonce in challenge["nonces"].items():
        reply = f"{lane.upper()}-REPLY {nonce}"
        evidence[lane] = {
            "carrier_acceptance": {"status": "accepted", "from": origin["address"], "to": recipient["address"]},
            "recipient_turn": {"direction": "incoming", "from": origin["address"],
                               "text": challenge["messages"][lane]},
            "reply_address": {"direction": "outgoing", "to": origin["address"], "text": reply},
            "origin_receipt": {"direction": "incoming", "from": recipient["address"], "text": reply},
        }
        for at, (step, actor) in enumerate(zip(STEPS, (origin, recipient, recipient, origin)), start=1):
            evidence[lane][step].update(nonce=nonce, at=at, host=actor["host"], session=actor["session"],
                                       source=f"{actor['session']}:transcript", source_kind="transcript")
    return challenge, evidence


def test_mismatched_reply_stops_after_the_verified_reply_address():
    challenge, evidence = _calibration()
    evidence["unimatrix"]["origin_receipt"]["text"] = "UNIMATRIX-REPLY wrong"
    result = verify(challenge, evidence)["unimatrix"]
    assert result["last_confirmed"] == "reply_address"
    assert result["first_missing"] == "origin_receipt"


def test_carrier_acceptance_and_a_successful_native_control_do_not_prove_delivery():
    challenge, evidence = _calibration()
    evidence["unimatrix"] = {"carrier_acceptance": evidence["unimatrix"]["carrier_acceptance"]}
    result = verify(challenge, evidence)
    assert result["native"]["status"] == "passed"
    assert result["unimatrix"]["last_confirmed"] == "carrier_acceptance"
    assert result["unimatrix"]["first_missing"] == "recipient_turn"


def test_matching_independent_transcript_receipts_pass():
    challenge, evidence = _calibration()
    assert verify(challenge, evidence)["unimatrix"]["status"] == "passed"


def test_a_memo_a_wrong_session_or_an_out_of_window_echo_cannot_confirm_origin_receipt():
    for change in ({"source_kind": "memo"}, {"session": "another-session"}, {"at": 6},
                   {"source": "sid-1:transcript"}):
        challenge, evidence = _calibration()
        evidence["unimatrix"]["origin_receipt"].update(change)
        assert verify(challenge, evidence)["unimatrix"]["first_missing"] == "origin_receipt"


def test_missing_roster_identity_is_retained_for_c3_replay():
    challenge, _ = _calibration()
    origin, recipient = challenge["origin"], challenge["recipient"]
    origin_row = {"session_id": origin["session"], "address": origin["address"], "kind": origin["kind"], "host": origin["host"],
                  "messaging_available": True}
    result = prepare(origin, recipient, {"rows": []}, {"rows": [origin_row]}, {}, 10, 0)
    assert result["route"] == "C3"
    assert result["first_missing"] == "address_resolution"
    assert result["missing_addresses"] == [{**recipient, "address": None}]
    assert "send_argv" not in result


def test_prepare_distinguishes_an_omitted_peer_from_an_unbound_peer():
    challenge, _ = _calibration()
    origin, recipient = challenge["origin"], challenge["recipient"]
    unbound = {"session_id": origin["session"], "address": None, "kind": origin["kind"],
               "messaging_available": True}
    result = prepare(origin, recipient, {"rows": []}, {"rows": [unbound]}, {}, 10, 0)
    assert result["status"] == "blocked"
    assert result["first_missing"] == "address_resolution"
    assert result["route"] == "C3"
    assert result["address_failures"] == {"origin": "address_unbound", "recipient": "session_omitted"}
    assert "send_argv" not in result


def test_roster_reports_ambiguous_identity_address_and_unavailable_messaging():
    peer = {"session": "named", "kind": "codex"}
    row = {"session_id": "named", "kind": "codex", "address": "named.local", "messaging_available": True}
    assert roster_address({"rows": [row, row]}, peer) == (None, "session_ambiguous")
    other = {**row, "session_id": "other"}
    assert roster_address({"rows": [row, other]}, peer) == (None, "address_ambiguous")
    offline = {**row, "address": None, "messaging_available": False}
    assert roster_address({"rows": [offline]}, peer) == (None, "messaging_unavailable")


def test_prepare_requires_the_roster_provider_for_the_exact_session():
    challenge, _ = _calibration()
    origin, recipient = challenge["origin"], challenge["recipient"]
    sender = {"session_id": origin["session"], "address": origin["address"],
              "kind": "codex", "host": origin["host"], "messaging_available": True}
    target = {"session_id": recipient["session"], "address": recipient["address"], "name": "recipient",
              "kind": "grok", "box": recipient["host"], "messaging_available": True}
    wrong_provider = {**target, "kind": "claude"}
    similar_alias = {**wrong_provider, "session_id": "synthetic", "address": "recipient.other"}
    refused = prepare(origin, recipient, {"rows": [wrong_provider]}, {"rows": [sender]}, {}, 10, 0)
    assert refused["first_missing"] == "address_resolution"
    assert refused["address_failures"] == {"recipient": "provider_mismatch"}
    assert "send_argv" not in refused

    visible = prepare(origin, recipient, {"rows": [similar_alias, target]}, {"rows": [sender]}, {}, 10, 0)
    assert visible["last_confirmed"] == "address_resolution"
    assert visible["first_missing"] == "installed_cutover"


def test_preparation_pins_the_installed_default_send_and_respects_disabled():
    challenge, _ = _calibration()
    origin, recipient = challenge["origin"], challenge["recipient"]
    client = str(Path.cwd() / "unimatrix-send.py")
    installs = {peer["host"]: {"revision": "a" * 40, "disabled": False, "C6": "record",
                               "C7": "record", "DR-605": "record", "python": sys.executable,
                               "send_client": client} for peer in (origin, recipient)}
    rosters = [{"result": {"rows": [{"session_id": peer["session"], "address": peer["address"], "kind": peer["kind"], "box": peer["host"],
                                     "messaging_available": True}]}} for peer in (recipient, origin)]
    ready = prepare(origin, recipient, *rosters, installs, 10, 0)
    assert ready["send_argv"] == [sys.executable, client, "--to", recipient["address"],
                                 ready["messages"]["unimatrix"]]
    assert ready["nonces"]["unimatrix"] != ready["nonces"]["native"]
    assert len(ready["nonces"]["unimatrix"]) == 32
    installs["far"]["disabled"] = True
    blocked = prepare(origin, recipient, *rosters, installs, 10, 0)
    assert (blocked["status"], blocked["first_missing"], blocked["host"]) == (
        "blocked", "installed_cutover", "far")
    assert "send_argv" not in blocked


def test_prepare_blocks_wrong_unknown_and_conflicting_endpoint_hosts():
    origin = {"session": "sid-a", "kind": "codex", "host": "machine-b"}
    target = {"session": "sid-b", "kind": "claude", "host": "machine-a"}
    sender = {"session_id": "sid-a", "kind": "codex", "address": "operator.machine-b",
              "messaging_available": True}
    receiver = {"session_id": "sid-b", "kind": "claude", "address": "receiver.machine-a",
                "box": "machine-a", "messaging_available": True}
    for tags, why in (({"host": "machine-a"}, "host_mismatch"), ({}, "host_unknown"),
                      ({"host": "machine-b", "box": "machine-a"}, "host_conflict")):
        result = prepare(origin, target, {"rows": [receiver]}, {"rows": [{**sender, **tags}]}, {}, 10, 0)
        assert result["address_failures"] == {"origin": why}
        assert "send_argv" not in result

    own = {"capture_host": "Machine-b", "rows": [
        receiver, {**sender, "is_self": True, "self_determination": "resolved"}]}
    assert roster_address({"rows": [sender]}, origin, own) == ("operator.machine-b", None)
    assert roster_address({"rows": [{**sender, "host": "machine-a"}]}, origin, own) == (None, "host_conflict")
    own["rows"][1]["self_determination"] = "unresolved"
    assert roster_address({"rows": [sender]}, origin, own) == (None, "host_unknown")


def test_held_is_a_blocked_observation_and_performance_absence_is_visible():
    challenge, evidence = _calibration()
    evidence["unimatrix"]["carrier_acceptance"]["status"] = "held"
    result = verify(challenge, evidence)
    assert result["unimatrix"]["status"] == "blocked"
    assert result["unimatrix"]["last_confirmed"] == "address_resolution"
    assert "local.send.local_op_process_ms" in result["missing_performance"]
    assert "far.idle.rss_bytes" in result["missing_performance"]


def test_verify_cli_requires_the_exact_box_qualified_reply_address(tmp_path, capsys):
    challenge, evidence = _calibration()
    challenge["recipient"]["kind"] = "claude"
    challenge_path = tmp_path / "challenge.json"
    evidence_path = tmp_path / "evidence.json"
    challenge_path.write_text(json.dumps(challenge), encoding="utf-8")
    argv = ["verify", str(challenge_path), str(evidence_path)]

    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["unimatrix"]["last_confirmed"] == "origin_receipt"

    evidence["unimatrix"]["reply_address"]["to"] = "origin.far [o]"
    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    assert main(argv) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["native"]["status"] == "passed"
    failure = report["unimatrix"]
    assert failure["status"] == "failed"
    assert failure["last_confirmed"] == "recipient_turn"
    assert failure["first_missing"] == "reply_address"
    assert failure["route"] == "C3"


if __name__ == "__main__":
    sys.exit(main())
