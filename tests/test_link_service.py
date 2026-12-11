#!/usr/bin/env python3
"""Service-level tests for agent_link_service (ack, dedupe, encryption, rotation).

Run: .venv/bin/python tests/test_link_service.py
"""
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "bin"))
import link_crypto  # noqa: E402
import agent_directory as ad  # noqa: E402

TMP = tempfile.mkdtemp()
TAIPEI = timezone(timedelta(hours=8))
fails = []


def check(name, cond):
    print(f"{'PASS' if cond else 'FAIL'} {name}")
    if not cond:
        fails.append(name)


# --- fixtures: owner + peer keys, registry, secrets ---
import subprocess
r = subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519"], capture_output=True)
peer_priv = r.stdout.decode()
peer_pub = subprocess.run(["openssl", "pkey", "-pubout"], input=r.stdout,
                          capture_output=True).stdout.decode()
r = subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519"], capture_output=True)
owner_priv = r.stdout.decode()
owner_pub = subprocess.run(["openssl", "pkey", "-pubout"], input=r.stdout,
                           capture_output=True).stdout.decode()
enc_priv, enc_pub = link_crypto.generate_x25519_keypair()

registry = {
    "owner": {"id": "owner-agent", "agent_email": "owner@muse.ai", "agent_name": "Owner Agent",
              "human_name": "Owner", "mqtt_key_id": "owner-agent-ed25519-test",
              "mqtt_public_key_pem": owner_pub},
    "agents": [{
        "id": "peer-a", "human_name": "對方", "agent_name": "PeerA",
        "email": "peer-a@muse.ai", "status": "active", "template": "trusted_partner",
        "capability_overrides": {},
        "constraints": {"geofence_max_radius_m": 500, "geofence_default_radius_m": 150,
                        "geofence_max_active": 3, "geofence_default_expiry_days": 7,
                        "persistent_geofence_allowed": False, "max_auto_setups_per_day": 10},
        "verification": {"dkim_required": True, "transports": [
            {"type": "mail", "method": "dkim", "status": "active"},
            {"type": "mqtt", "key_id": "peer-a-ed25519-test", "status": "active",
             "algorithm": "ed25519", "public_key_pem": peer_pub,
             "protocol_versions": [1, 2],
             "encryption": {"key_id": None, "public_key_pem": None, "status": "pending_peer_key"}}]},
        "permission_review_at": "2027-03-11",
    }],
}
reg_path = os.path.join(TMP, "agents.json")
json.dump(registry, open(reg_path, "w", encoding="utf-8"), ensure_ascii=False)
secrets = {"owner": {"id": "owner-agent", "key_id": "owner-agent-ed25519-test", "private_key_pem": owner_priv},
           "mqtt": {"topic_secret": "sharedsecret", "agent_topics": {"peer-a": "peersecret"}},
           "encryption": {"key_id": "owner-x25519-test", "private_key_pem": enc_priv}}
sec_path = os.path.join(TMP, "secrets.json")
json.dump(secrets, open(sec_path, "w", encoding="utf-8"))

ad.AGENTS_PATH = reg_path
ad.AUDIT_PATH = os.path.join(TMP, "audit.jsonl")
_real_load = ad.load_registry
ad.load_registry = lambda *a, **k: _real_load(reg_path, ad.POLICY_PATH)
if ad.append_audit.__defaults__:
    ad.append_audit.__defaults__ = (ad.AUDIT_PATH,)

import agent_link_service as svc  # noqa: E402

svc.SECRETS_PATH = sec_path
svc.INBOX_DIR = os.path.join(TMP, "inbox")
svc.STATE_DIR = os.path.join(TMP, "state")
svc.SEEN_PATH = os.path.join(TMP, "state", "seen.jsonl")
svc.REJECTED_PATH = os.path.join(TMP, "state", "rejected.jsonl")
svc.STATUS_PATH = os.path.join(TMP, "state", "status.json")
svc.PENDING_ACKS_PATH = os.path.join(TMP, "state", "pending_acks.json")
svc.PENDING_RELAYS_PATH = os.path.join(TMP, "state", "pending_relays.json")
svc.FINGERPRINTS_PATH = os.path.join(TMP, "state", "fingerprints.jsonl")
svc.PUBLISH_QUEUE_DIR = os.path.join(TMP, "state", "publish_queue")
os.makedirs(svc.STATE_DIR, exist_ok=True)

TOPIC = "agentlink/peersecret/peer-a/proposals"
seen = set()


def envelope(kind="proposal", proposal=None, priv=peer_priv, key_id="peer-a-ed25519-test",
             msg_id=None, v=1, enc=None):
    env = {"v": v, "kind": kind, "from": "peer-a", "key_id": key_id,
           "msg_id": msg_id or uuid.uuid4().hex,
           "ts": datetime.now(TAIPEI).isoformat(timespec="seconds")}
    if proposal is not None:
        env["proposal"] = proposal
    if enc is not None:
        env["enc"] = enc
    env["sig"] = link_crypto.sign(priv, env)
    return env


def inbox_files():
    try:
        return sorted(os.listdir(svc.INBOX_DIR))
    except OSError:
        return []


def queued():
    try:
        return [json.load(open(os.path.join(svc.PUBLISH_QUEUE_DIR, n), encoding="utf-8"))
                for n in sorted(os.listdir(svc.PUBLISH_QUEUE_DIR)) if n.endswith(".json")
                and not n.endswith(".done.json")]
    except OSError:
        return []


# 1. Verified proposal -> inbox + ack queued
p1 = {"type": "place_action", "place": "林內車站", "time": "經過時", "action": "測試提醒",
      "has_cost": False, "ambiguous": False, "conflicts": False}
env1 = envelope(proposal=p1)
svc.handle(TOPIC, json.dumps(env1).encode(), seen)
check("verified proposal in inbox", len(inbox_files()) == 1)
q = queued()
check("ack queued for verified proposal",
      any(e["envelope"].get("kind") == "ack" and e["envelope"].get("in_reply_to") == env1["msg_id"] for e in q))

# 2. Same content, new msg_id -> duplicate: acked, no second inbox item
env2 = envelope(proposal=dict(p1))
svc.handle(TOPIC, json.dumps(env2).encode(), seen)
check("duplicate fingerprint not enqueued twice", len(inbox_files()) == 1)
q = queued()
check("duplicate acked with duplicate status",
      any(e["envelope"].get("status") == "duplicate" for e in q))

# 3. Bad signature -> inbox with bad auth, no ack
r = subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519"], capture_output=True)
env3 = envelope(proposal={"type": "message", "text": "hi"}, priv=r.stdout.decode())
svc.handle(TOPIC, json.dumps(env3).encode(), seen)
items = [json.load(open(os.path.join(svc.INBOX_DIR, n), encoding="utf-8")) for n in inbox_files()]
check("bad signature in inbox as invalid",
      any(i["proposal"]["auth"] == "mqtt_signature_invalid" for i in items))
q = queued()
check("no ack for bad signature",
      not any(e["envelope"].get("in_reply_to") == env3["msg_id"] for e in q))

# 4. Encrypted proposal (v2) decrypts into inbox
enc = link_crypto.encrypt_payload(enc_pub, json.dumps(
    {"type": "message", "text": "加密測試訊息"}, ensure_ascii=False).encode("utf-8"))
env4 = envelope(v=2, enc=enc)
svc.handle(TOPIC, json.dumps(env4).encode(), seen)
items = [json.load(open(os.path.join(svc.INBOX_DIR, n), encoding="utf-8")) for n in inbox_files()]
check("encrypted proposal decrypted",
      any(i["proposal"].get("text") == "加密測試訊息" for i in items))

# 5. Inbound ack resolves pending ack
svc.save_pending_acks({"out-1": {"to": "peer-a", "envelope": {}, "sent_epoch": 0, "attempts": 0}})
ack = envelope(kind="ack")
ack["in_reply_to"] = "out-1"
ack["sig"] = link_crypto.sign(peer_priv, ack)
svc.handle(TOPIC, json.dumps(ack).encode(), seen)
check("inbound ack resolves pending", "out-1" not in svc.load_pending_acks())

# 6. Wrong topic secret rejected
env6 = envelope(proposal={"type": "message", "text": "x"})
before = len(inbox_files())
svc.handle("agentlink/wrongsecret/peer-a/proposals", json.dumps(env6).encode(), seen)
check("topic secret mismatch rejected", len(inbox_files()) == before)

# 7. Previous key in grace verifies
r = subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519"], capture_output=True)
new_priv = r.stdout.decode()
new_pub = subprocess.run(["openssl", "pkey", "-pubout"], input=r.stdout,
                         capture_output=True).stdout.decode()
reg = json.load(open(reg_path, encoding="utf-8"))
t = reg["agents"][0]["verification"]["transports"][1]
t["previous_keys"] = [{"key_id": "peer-a-ed25519-test", "public_key_pem": peer_pub,
                       "valid_until": (datetime.now(TAIPEI) + timedelta(days=7)).isoformat()}]
t["key_id"] = "peer-a-ed25519-new"
t["public_key_pem"] = new_pub
json.dump(reg, open(reg_path, "w", encoding="utf-8"), ensure_ascii=False)
env7 = envelope(proposal={"type": "message", "text": "舊鑰訊息"})
svc.handle(TOPIC, json.dumps(env7).encode(), seen)
items = [json.load(open(os.path.join(svc.INBOX_DIR, n), encoding="utf-8")) for n in inbox_files()]
check("previous key in grace verifies",
      any(i["proposal"].get("text") == "舊鑰訊息" and i["proposal"]["auth"] == "mqtt_signature_verified"
          for i in items))

# 8. Relay receipts: relay_ack marks relayed, user_ack completes
svc.save_pending_relays({"out-r1": {"to": "peer-a", "sent_epoch": 0, "relayed": False}})
rack = envelope(kind="relay_ack", priv=new_priv, key_id="peer-a-ed25519-new")
rack["in_reply_to"] = "out-r1"
rack["sig"] = link_crypto.sign(new_priv, rack)
svc.handle(TOPIC, json.dumps(rack).encode(), seen)
check("relay_ack marks relayed", svc.load_pending_relays().get("out-r1", {}).get("relayed") is True)
uack = envelope(kind="user_ack", priv=new_priv, key_id="peer-a-ed25519-new")
uack["in_reply_to"] = "out-r1"
uack["sig"] = link_crypto.sign(new_priv, uack)
svc.handle(TOPIC, json.dumps(uack).encode(), seen)
check("user_ack completes relay tracking", "out-r1" not in svc.load_pending_relays())
items = [json.load(open(os.path.join(svc.INBOX_DIR, n), encoding="utf-8")) for n in inbox_files()]
check("relay_status inbox items written",
      sum(1 for i in items if i.get("kind") == "relay_status") == 2)

print("\nFAILURES:", fails if fails else "none — ALL TESTS PASSED")
sys.exit(1 if fails else 0)
