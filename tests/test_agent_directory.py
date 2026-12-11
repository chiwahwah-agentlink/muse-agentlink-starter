#!/usr/bin/env python3
"""Decision-logic tests for the agent directory. Run: python3 tests/test_agent_directory.py"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin"))
import agent_directory as ad

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
policy = ad.load_json(os.path.join(BASE, "policy.json"), {})
registry = {
    "owner": {"id": "owner-agent", "agent_email": "owner@muse.ai", "agent_name": "Owner Agent",
              "human_name": "Owner", "mqtt_key_id": "owner-agent-ed25519-test",
              "mqtt_public_key_pem": "-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----"},
    "agents": [{
        "id": "peer-agent", "email": "peer@muse.ai", "agent_name": "Peer Agent", "human_name": "Peer",
        "status": "active", "template": "trusted_partner", "capability_overrides": {},
        "constraints": {"geofence_default_radius_m": 150, "geofence_max_radius_m": 500,
                        "geofence_max_active": 3, "geofence_default_expiry_days": 7,
                        "max_auto_setups_per_day": 10, "persistent_geofence_allowed": False},
        "permission_review_at": "2999-01-01",
        "verification": {"transports": [
            {"type": "mail", "method": "dkim", "status": "active"},
            {"type": "mqtt", "algorithm": "ed25519", "key_id": "peer-agent-ed25519-test",
             "status": "active", "public_key_pem": "-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----",
             "protocol_versions": [1, 2]}]},
        "declared_capabilities": {"geofence": False, "reminder": True, "calendar": True, "message_relay": True},
    }],
}
TMP = tempfile.mkdtemp()
AUDIT = os.path.join(TMP, "audit.jsonl")

fails = []


def check(name, proposal, expect):
    d = ad.check_proposal(proposal, registry, policy, AUDIT)
    ok = d["decision"] == expect
    print(f"{'PASS' if ok else 'FAIL'} {name}: got {d['decision']}, want {expect} ({'; '.join(d['reasons'])})")
    if not ok:
        fails.append(name)
    return d


PEER = "peer@muse.ai"
base = {"from_email": PEER, "auth": "dkim_authenticated", "type": "place_action",
        "place": "林內郵局（中正路332號）", "time": "經過時", "action": "寄信",
        "has_cost": False, "ambiguous": False, "conflicts": False}

d = check("trusted peer concrete place action auto-accepts", dict(base), "auto")
assert "create_geofence" in d["allowed_actions"] and "send_acceptance_reply" in d["allowed_actions"]
assert d["constraints_applied"]["geofence_radius_m"] == 150

d = check("radius clamped to agent max", dict(base, requested_radius_m=5000), "auto")
assert d["constraints_applied"]["geofence_radius_m"] == 500

check("cost proposal asks", dict(base, has_cost=True), "ask")
check("never-delegable payment asks", dict(base, never_delegable=["payment"]), "ask")
check("ambiguous asks", dict(base, ambiguous=True), "ask")
check("conflict asks", dict(base, conflicts=True), "ask")
check("missing place asks", dict(base, place=""), "ask")
check("persistent geofence asks (not permitted)", dict(base, persistent=True), "ask")
check("quarantine warns and asks", dict(base, auth="quarantine"), "ask")
check("auth failure warns and asks", dict(base, auth="auth_failure"), "ask")
check("unauthenticated asks (DKIM required)", dict(base, auth="unauthenticated"), "ask")
check("unknown agent asks onboarding", dict(base, from_email="stranger@muse.ai"), "ask")
check("plain message is notify-only", {"from_email": PEER, "auth": "dkim_authenticated",
                                       "type": "message"}, "notify_only")

# --- MQTT channel ---
reg_mqtt = json.loads(json.dumps(registry))
for t in reg_mqtt["agents"][0]["verification"]["transports"]:
    if t["type"] == "mqtt":
        t["status"] = "active"
        t["public_key_pem"] = "-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----"
mqtt_base = {"agent_id": "peer-agent", "channel": "mqtt",
             "auth": "mqtt_signature_verified", "key_id": "peer-agent-ed25519-test",
             "msg_id": "test-msg-1", "type": "place_action",
             "place": "林內國小（中正路111號）", "time": "經過時", "action": "送貨",
             "has_cost": False, "ambiguous": False, "conflicts": False}


def check_mqtt(name, proposal, reg, expect, audit=AUDIT):
    d = ad.check_proposal(proposal, reg, policy, audit)
    ok = d["decision"] == expect
    print(f"{'PASS' if ok else 'FAIL'} {name}: got {d['decision']}, want {expect} ({'; '.join(d['reasons'])})")
    if not ok:
        fails.append(name)
    return d


d = check_mqtt("mqtt verified signature auto-accepts", dict(mqtt_base), reg_mqtt, "auto")
assert d["channel"] == "mqtt" and d["msg_id"] == "test-msg-1"
check_mqtt("mqtt signature invalid warns and asks",
           dict(mqtt_base, auth="mqtt_signature_invalid"), reg_mqtt, "ask")
check_mqtt("mqtt replay warns and asks",
           dict(mqtt_base, auth="mqtt_replay"), reg_mqtt, "ask")
check_mqtt("mqtt stale timestamp warns and asks",
           dict(mqtt_base, auth="mqtt_stale_timestamp"), reg_mqtt, "ask")
check_mqtt("mqtt key mismatch asks",
           dict(mqtt_base, key_id="other-key"), reg_mqtt, "ask")
import copy as _copy
reg_pending = _copy.deepcopy(reg_mqtt)
for _a in reg_pending["agents"]:
    for _t in _a.get("verification", {}).get("transports", []):
        if _t.get("type") == "mqtt":
            _t["status"] = "pending_peer_key"
check_mqtt("mqtt transport still pending asks",
           dict(mqtt_base), reg_pending, "ask")
check_mqtt("mqtt channel with mail auth asks",
           dict(mqtt_base, auth="dkim_authenticated"), reg_mqtt, "ask")
check_mqtt("unknown channel asks",
           dict(mqtt_base, channel="sms"), reg_mqtt, "ask")
check_mqtt("mqtt cost proposal asks",
           dict(mqtt_base, has_cost=True), reg_mqtt, "ask")
check_mqtt("mqtt plain message is notify-only",
           {"agent_id": "peer-agent", "channel": "mqtt",
            "auth": "mqtt_signature_verified", "key_id": "peer-agent-ed25519-test",
            "msg_id": "test-msg-2", "type": "message"}, reg_mqtt, "notify_only")

# Daily cap counts across channels: 2 mail autos + 1 mqtt auto -> next asks.
# Fixture pins the cap at 3 so the test is independent of the live registry value.
reg_cap = _copy.deepcopy(reg_mqtt)
for _a in reg_cap["agents"]:
    _a.setdefault("constraints", {})["max_auto_setups_per_day"] = 3
AUDIT2 = os.path.join(TMP, "audit2.jsonl")
for ch in ("mail", "mail", "mqtt"):
    ad.append_audit({"event": "proposal_decision", "agent_id": "peer-agent",
                     "decision": "auto", "channel": ch}, AUDIT2)
check_mqtt("daily cap counts across channels", dict(mqtt_base), reg_cap, "ask", audit=AUDIT2)

# Daily cap: seed 3 auto decisions today, next must ask.
for _ in range(3):
    ad.append_audit({"event": "proposal_decision", "agent_id": "peer-agent",
                     "decision": "auto"}, AUDIT)
d = ad.check_proposal(dict(base), reg_cap, policy, AUDIT)
ok = d["decision"] == "ask"
print(f"{'PASS' if ok else 'FAIL'} daily auto cap asks: got {d['decision']}, want ask ({'; '.join(d['reasons'])})")
if not ok:
    fails.append("daily auto cap asks")

# Revoked agent denied.
reg2 = json.loads(json.dumps(registry))
reg2["agents"][0]["status"] = "revoked"
d = ad.check_proposal(dict(base), reg2, policy, AUDIT)
print(f"{'PASS' if d['decision'] == 'deny' else 'FAIL'} revoked agent denied: got {d['decision']}")
if d["decision"] != "deny":
    fails.append("revoked")

# Proposer template requires approval.
reg3 = json.loads(json.dumps(registry))
reg3["agents"][0]["template"] = "proposer"
d = ad.check_proposal(dict(base), reg3, policy, AUDIT)
print(f"{'PASS' if d['decision'] == 'ask' else 'FAIL'} proposer asks: got {d['decision']}")
if d["decision"] != "ask":
    fails.append("proposer")

# Demand-driven grant: notify_only agent proposing a place action asks with capability_not_enabled.
reg4 = json.loads(json.dumps(registry))
reg4["agents"][0]["template"] = "notify_only"
d = ad.check_proposal(dict(base), reg4, policy, AUDIT)
ok = d["decision"] == "ask" and any(r.startswith("capability_not_enabled") for r in d["reasons"])
print(f"{'PASS' if ok else 'FAIL'} capability_not_enabled asks for grant: got {d['decision']} ({'; '.join(d['reasons'])})")
if not ok:
    fails.append("capability_not_enabled")

# Pending decisions derivation: ask entries surface until resolved.
AUDIT3 = os.path.join(TMP, "audit3.jsonl")
ad.append_audit({"event": "proposal_decision", "agent_id": "peer-agent",
                 "decision": "ask", "msg_id": "pd-1", "channel": "mqtt",
                 "reasons": ["capability_not_enabled:propose_place_action"],
                 "proposal": {"type": "place_action", "place": "林內車站", "action": "送貨"}}, AUDIT3)
pend = ad.pending_decisions(AUDIT3)
ok = len(pend) == 1 and pend[0]["decision_id"] == "pd-1"
print(f"{'PASS' if ok else 'FAIL'} pending decision surfaces: {pend}")
if not ok:
    fails.append("pending_decisions")
ad.append_audit({"event": "decision_resolved", "msg_id": "pd-1", "decision_id": "pd-1",
                 "resolution": "allow_once"}, AUDIT3)
ok = ad.pending_decisions(AUDIT3) == []
print(f"{'PASS' if ok else 'FAIL'} resolved decision leaves pending list")
if not ok:
    fails.append("pending_resolved")

# Previous transport key matches within grace, not after expiry.
t_fix = {"key_id": "new-key", "previous_keys": [
    {"key_id": "old-key", "valid_until": "2999-01-01T00:00:00+08:00"},
    {"key_id": "expired-key", "valid_until": "2000-01-01T00:00:00+08:00"}]}
ok = ad.transport_key_matches(t_fix, "old-key") and not ad.transport_key_matches(t_fix, "expired-key")
print(f"{'PASS' if ok else 'FAIL'} previous key grace matching")
if not ok:
    fails.append("previous_key_grace")

print("\n" + ("ALL TESTS PASSED" if not fails else f"FAILURES: {fails}"))
sys.exit(1 if fails else 0)
