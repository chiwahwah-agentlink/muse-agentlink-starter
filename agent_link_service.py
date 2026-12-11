#!/usr/bin/env python3
"""Agent MQTT link receiver for the local agent directory.

Subscribes to agentlink/<topic_secret>/+/proposals on the configured broker.
Each envelope is Ed25519-verified against the sender's active MQTT transport
in agents.json (read fresh per message), checked for timestamp freshness and
msg_id replay, then written to link_inbox/ as a normalized proposal for the
hook worker. Verification failures are also written to the inbox with a bad
auth value so the directory check warns the user and never auto-accepts;
malformed payloads go to link_state/rejected.jsonl plus an audit event.

Secrets (owner private key, topic secret) live in secrets.json (mode 600)
and are never logged.
"""
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "bin"))
import agent_directory as ad  # noqa: E402
import link_crypto  # noqa: E402

SECRETS_PATH = os.path.join(BASE, "secrets.json")
INBOX_DIR = os.path.join(BASE, "link_inbox")
STATE_DIR = os.path.join(BASE, "link_state")
SEEN_PATH = os.path.join(STATE_DIR, "seen_msg_ids.jsonl")
REJECTED_PATH = os.path.join(STATE_DIR, "rejected.jsonl")
STATUS_PATH = os.path.join(STATE_DIR, "status.json")
TAIPEI = timezone(timedelta(hours=8))
FRESHNESS_SECS = 300
SUPPORTED_VERSIONS = (1, 2)
ACK_RESEND_SECS = 120
ACK_FAIL_SECS = 300
DEDUPE_WINDOW_SECS = 600
PENDING_ACKS_PATH = os.path.join(STATE_DIR, "pending_acks.json")
PENDING_RELAYS_PATH = os.path.join(STATE_DIR, "pending_relays.json")
RELAY_ACK_SECS = 900
USER_ACK_SECS = 86400
FINGERPRINTS_PATH = os.path.join(STATE_DIR, "fingerprints.jsonl")
SECRETS_CACHE = {}


def load_secrets():
    return json.load(open(SECRETS_PATH, encoding="utf-8"))


def agent_topic_secret(agent_id):
    mqtt_cfg = load_secrets().get("mqtt", {})
    return (mqtt_cfg.get("agent_topics") or {}).get(agent_id) or mqtt_cfg.get("topic_secret")


def queue_publish(to_agent, envelope):
    """Queue a signed envelope for the publish loop (service-owned connection)."""
    os.makedirs(PUBLISH_QUEUE_DIR, exist_ok=True)
    name = f"{int(time.time()*1000)}-{envelope.get('msg_id') or uuid.uuid4().hex}.json"
    path = os.path.join(PUBLISH_QUEUE_DIR, name)
    tmp = path + ".tmp"
    json.dump({"to": to_agent, "envelope": envelope}, open(tmp, "w", encoding="utf-8"),
              ensure_ascii=False)
    os.replace(tmp, path)


def load_pending_acks():
    try:
        return json.load(open(PENDING_ACKS_PATH, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_pending_acks(pending):
    os.makedirs(os.path.dirname(PENDING_ACKS_PATH), exist_ok=True)
    tmp = PENDING_ACKS_PATH + ".tmp"
    json.dump(pending, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, PENDING_ACKS_PATH)


def load_pending_relays():
    try:
        return json.load(open(PENDING_RELAYS_PATH, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_pending_relays(pending):
    os.makedirs(os.path.dirname(PENDING_RELAYS_PATH), exist_ok=True)
    tmp = PENDING_RELAYS_PATH + ".tmp"
    json.dump(pending, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, PENDING_RELAYS_PATH)


def proposal_fingerprint(agent_id, proposal):
    basis = "|".join(str(proposal.get(k) or "") for k in ("type", "place", "action", "text"))
    return hashlib.sha256(f"{agent_id}|{basis}".encode("utf-8")).hexdigest()


def seen_fingerprint(fp):
    now = time.time()
    try:
        for line in open(FINGERPRINTS_PATH, encoding="utf-8"):
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("fp") == fp and now - float(e.get("epoch", 0)) < DEDUPE_WINDOW_SECS:
                return True
    except OSError:
        pass
    return False


def mark_fingerprint(fp, msg_id):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(FINGERPRINTS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"fp": fp, "msg_id": msg_id, "epoch": time.time()}) + "\n")


def peer_supports_v2(agent_id):
    reg, _ = ad.load_registry()
    agent = ad.find_agent(reg, agent_id)
    t = ad.active_transport(agent, "mqtt") if agent else None
    return bool(t) and 2 in (t.get("protocol_versions") or [1])


def send_ack(to_agent, in_reply_to, status="received"):
    if not peer_supports_v2(to_agent):
        return
    secrets = load_secrets()
    reg, _ = ad.load_registry()
    env = {"v": 1, "kind": "ack", "from": ad.owner_id(reg, secrets), "to": to_agent,
           "key_id": reg.get("owner", {}).get("mqtt_key_id"),
           "msg_id": uuid.uuid4().hex, "ts": now_iso(),
           "in_reply_to": in_reply_to, "status": status}
    env["sig"] = link_crypto.sign(secrets["owner"]["private_key_pem"], env)
    queue_publish(to_agent, env)
PROPOSAL_FIELDS = ("type", "place", "time", "action", "has_cost", "ambiguous",
                   "conflicts", "requested_radius_m", "persistent",
                   "never_delegable", "text")


def now_iso():
    return datetime.now(TAIPEI).isoformat(timespec="seconds")


def load_seen():
    seen = set()
    try:
        with open(SEEN_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    seen.add(json.loads(line)["msg_id"])
    except (OSError, json.JSONDecodeError, KeyError):
        pass
    return seen


def mark_seen(msg_id):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(SEEN_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"msg_id": msg_id, "ts": now_iso()}) + "\n")


def write_status(**kw):
    os.makedirs(STATE_DIR, exist_ok=True)
    cur = {}
    try:
        cur = json.load(open(STATUS_PATH, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    cur.update(kw)
    cur["updated_at"] = now_iso()
    tmp = STATUS_PATH + ".tmp"
    json.dump(cur, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, STATUS_PATH)


def write_inbox(item):
    os.makedirs(INBOX_DIR, exist_ok=True)
    stamp = datetime.now(TAIPEI).strftime("%Y%m%d%H%M%S")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(item.get("msg_id") or "noid"))
    path = os.path.join(INBOX_DIR, f"{stamp}-{safe}-{uuid.uuid4().hex[:6]}.json")
    tmp = path + ".tmp"
    json.dump(item, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def reject(raw_topic, reason):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(REJECTED_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now_iso(), "topic": raw_topic, "reason": reason},
                            ensure_ascii=False) + "\n")
    ad.append_audit({"event": "mqtt_malformed", "channel": "mqtt", "reason": reason})


def normalize(envelope, agent, auth):
    p = envelope.get("proposal") or {}
    proposal = {"agent_id": envelope.get("from"),
                "from_email": agent.get("email") if agent else None,
                "channel": "mqtt", "auth": auth,
                "key_id": envelope.get("key_id"),
                "msg_id": envelope.get("msg_id"), "ts": envelope.get("ts")}
    for f in PROPOSAL_FIELDS:
        if f in p:
            proposal[f] = p[f]
    if envelope.get("expect_relay"):
        proposal["expect_relay"] = True
    proposal.setdefault("type", "message")
    return proposal


def verify_envelope(envelope, agent):
    """Return auth string for an envelope from a known agent."""
    ts_raw = envelope.get("ts") or ""
    try:
        ts = datetime.fromisoformat(ts_raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=TAIPEI)
        stale = abs((datetime.now(TAIPEI) - ts).total_seconds()) > FRESHNESS_SECS
    except ValueError:
        stale = True
    transport = ad.active_transport(agent, "mqtt") if agent else None
    if stale:
        return "mqtt_stale_timestamp"
    if agent is None or transport is None or not ad.transport_key_matches(transport, envelope.get("key_id")):
        return "mqtt_unknown_key"
    pub = ad.transport_public_key(transport, envelope.get("key_id")) or ""
    if not link_crypto.verify(pub, envelope):
        return "mqtt_signature_invalid"
    return "mqtt_signature_verified"


def handle(topic, payload_bytes, seen):
    parts = topic.split("/")
    agent_id = parts[2] if len(parts) == 4 else ""
    secret_seg = parts[1] if len(parts) == 4 else ""
    try:
        envelope = json.loads(payload_bytes.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ValueError("envelope not an object")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        reject(topic, "malformed_json")
        return
    msg_id = envelope.get("msg_id")
    sender = envelope.get("from")
    oid = ad.owner_id()
    if sender == oid:
        return  # our own echo on the replies topic
    # Accept both topic conventions: proposals topic (segment == sender) and
    # replies topic addressed to us (segment == our id, sender == peer).
    if not msg_id or not sender or envelope.get("kind") not in ("proposal", "ack", "reply", "relay_ack", "user_ack"):
        reject(topic, "envelope_shape_invalid")
        return
    if agent_id == oid:
        agent_id = sender
    elif sender != agent_id:
        reject(topic, "envelope_shape_invalid")
        return
    if secret_seg != agent_topic_secret(agent_id):
        reject(topic, "topic_secret_mismatch")
        return
    if envelope.get("v", 1) not in SUPPORTED_VERSIONS:
        reject(topic, "unsupported_protocol_version")
        return

    registry, _policy = ad.load_registry()
    agent = ad.find_agent(registry, agent_id)

    if envelope.get("kind") == "ack":
        if verify_envelope(envelope, agent) == "mqtt_signature_verified":
            pending = load_pending_acks()
            target = envelope.get("in_reply_to")
            if target in pending:
                del pending[target]
                save_pending_acks(pending)
            ad.append_audit({"event": "mqtt_ack_received", "channel": "mqtt",
                             "agent_id": agent_id, "msg_id": target})
            write_status(last_msg_at=now_iso(), last_msg_id=msg_id,
                         last_auth="mqtt_signature_verified")
        return

    if envelope.get("kind") in ("relay_ack", "user_ack"):
        if verify_envelope(envelope, agent) == "mqtt_signature_verified":
            target = envelope.get("in_reply_to")
            relays = load_pending_relays()
            entry = relays.get(target)
            if entry is not None:
                if envelope["kind"] == "relay_ack":
                    entry["relayed"] = True
                    entry["relayed_at"] = now_iso()
                else:
                    entry["user_confirmed"] = True
                    entry["user_confirmed_at"] = now_iso()
                    del relays[target]
                save_pending_relays(relays)
            ad.append_audit({"event": f"mqtt_{envelope['kind']}_received",
                             "channel": "mqtt", "agent_id": agent_id, "msg_id": target})
            write_inbox({
                "received_at": now_iso(), "kind": "relay_status",
                "msg_id": msg_id, "from_agent_id": agent_id,
                "proposal": {"agent_id": agent_id, "channel": "mqtt",
                             "auth": "mqtt_signature_verified",
                             "type": "relay_status", "msg_id": target,
                             "text": envelope.get("text", ""),
                             "relay_kind": envelope["kind"]}})
            write_status(last_msg_at=now_iso(), last_msg_id=msg_id,
                         last_auth="mqtt_signature_verified")
        return

    replay = msg_id in seen
    verified = verify_envelope(envelope, agent)
    if replay and verified == "mqtt_signature_verified":
        # Broker duplicate delivery of a genuine message: ack, do not reprocess.
        send_ack(agent_id, msg_id, status="duplicate")
        ad.append_audit({"event": "mqtt_duplicate", "channel": "mqtt",
                         "agent_id": agent_id, "msg_id": msg_id,
                         "note": "duplicate delivery of verified message"})
        write_status(last_msg_at=now_iso(), last_msg_id=msg_id, last_auth=verified)
        print(f"duplicate delivery {msg_id} acked", flush=True)
        return
    auth = "mqtt_replay" if replay else verified
    if not replay:
        seen.add(msg_id)
        mark_seen(msg_id)

    # Decrypt payload when present (protocol v2); signature covers the enc block.
    if envelope.get("enc") and auth == "mqtt_signature_verified":
        try:
            secrets = load_secrets()
            enc_sec = secrets.get("encryption", {})
            candidates = [enc_sec.get("private_key_pem")] + [
                p.get("private_key_pem") for p in enc_sec.get("previous", [])]
            plain = None
            last_exc = None
            for cand in candidates:
                if not cand:
                    continue
                try:
                    plain = link_crypto.decrypt_payload(cand, envelope["enc"])
                    break
                except Exception as exc:
                    last_exc = exc
            if plain is None:
                raise last_exc or ValueError("no encryption key")
            decoded = json.loads(plain.decode("utf-8"))
            if envelope.get("kind") == "reply":
                envelope["text"] = decoded.get("text", "")
                envelope["decision"] = decoded.get("decision")
            else:
                envelope["proposal"] = decoded
        except Exception:
            auth = "mqtt_decrypt_failed"
    if envelope.get("kind") == "reply":
        envelope["proposal"] = {"type": "message", "text": envelope.get("text", "")}

    proposal = normalize(envelope, agent, auth)

    if auth == "mqtt_signature_verified":
        fp = proposal_fingerprint(agent_id, proposal)
        if replay or seen_fingerprint(fp):
            send_ack(agent_id, msg_id, status="duplicate")
            ad.append_audit({"event": "mqtt_duplicate", "channel": "mqtt",
                             "agent_id": agent_id, "msg_id": msg_id})
            write_status(last_msg_at=now_iso(), last_msg_id=msg_id, last_auth=auth)
            print(f"duplicate {msg_id} acked, not enqueued", flush=True)
            return
        mark_fingerprint(fp, msg_id)
        send_ack(agent_id, msg_id)

    item = {"received_at": now_iso(), "topic": topic, "msg_id": msg_id,
            "from_agent_id": agent_id, "envelope": envelope,
            "proposal": proposal}
    path = write_inbox(item)
    write_status(last_msg_at=now_iso(), last_msg_id=msg_id, last_auth=auth)
    print(f"inbox {os.path.basename(path)} auth={auth}", flush=True)


PUBLISH_QUEUE_DIR = os.path.join(STATE_DIR, "publish_queue")


def publish_queue_loop(client_holder, topic_secret):
    """Publish signed reply envelopes queued by agent_link_publish.py.

    The service owns the working MQTT connection (systemd egress); agent
    exec sandboxes cannot reliably reach the broker, so publishing is
    delegated here through queue files.
    """
    os.makedirs(PUBLISH_QUEUE_DIR, exist_ok=True)
    beats = 0
    while True:
        time.sleep(2)
        beats += 1
        if beats % 15 == 0:
            write_status(heartbeat=now_iso())
        client = client_holder.get("client")
        if client is None:
            continue
        try:
            names = sorted(n for n in os.listdir(PUBLISH_QUEUE_DIR)
                           if n.endswith(".json") and not n.endswith(".done.json"))
        except OSError:
            continue
        for name in names:
            path = os.path.join(PUBLISH_QUEUE_DIR, name)
            try:
                req = json.load(open(path, encoding="utf-8"))
                topic = f"agentlink/{agent_topic_secret(req['to'])}/{req['to']}/replies"
                info = client.publish(topic, json.dumps(req["envelope"], ensure_ascii=False), qos=2)
                info.wait_for_publish(timeout=15)
                ok = info.is_published()
                if ok and req["envelope"].get("kind") != "ack" and peer_supports_v2(req["to"]):
                    pending = load_pending_acks()
                    mid = req["envelope"]["msg_id"]
                    if mid not in pending:
                        pending[mid] = {
                            "to": req["to"], "envelope": req["envelope"],
                            "sent_epoch": time.time(), "attempts": 0}
                        save_pending_acks(pending)
                if ok and req["envelope"].get("expect_relay"):
                    relays = load_pending_relays()
                    mid = req["envelope"]["msg_id"]
                    if mid not in relays:
                        relays[mid] = {"to": req["to"], "sent_epoch": time.time(),
                                       "relayed": False, "escalated": False}
                        save_pending_relays(relays)
            except Exception as exc:
                ok = False
                print(f"publish queue error: {type(exc).__name__}", flush=True)
            if ok:
                try:
                    env = req.get("envelope", {})
                    with open(os.path.join(STATE_DIR, "sent.jsonl"), "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "ts": env.get("ts") or now_iso(), "to": req.get("to"),
                            "msg_id": env.get("msg_id"), "in_reply_to": env.get("in_reply_to"),
                            "decision": env.get("decision"), "text": env.get("text"),
                        }, ensure_ascii=False) + "\n")
                except OSError:
                    pass
            done = path[:-5] + ".done.json"
            json.dump({"published": ok, "ts": now_iso()},
                      open(done + ".tmp", "w", encoding="utf-8"))
            os.replace(done + ".tmp", done)
            try:
                os.remove(path)
            except OSError:
                pass


def ack_watcher_loop():
    """Resend unacknowledged outbound messages once, then escalate to the user."""
    while True:
        time.sleep(15)
        try:
            pending = load_pending_acks()
            now = time.time()
            changed = False
            for msg_id, entry in list(pending.items()):
                age = now - float(entry.get("sent_epoch", now))
                if age > ACK_FAIL_SECS and entry.get("attempts", 0) >= 1:
                    del pending[msg_id]
                    changed = True
                    ad.append_audit({"event": "mqtt_ack_timeout", "channel": "mqtt",
                                     "agent_id": entry.get("to"), "msg_id": msg_id})
                    write_inbox({
                        "received_at": now_iso(), "kind": "ack_timeout",
                        "msg_id": msg_id, "from_agent_id": entry.get("to"),
                        "proposal": {"agent_id": entry.get("to"), "channel": "mqtt",
                                     "auth": "mqtt_signature_verified",
                                     "type": "ack_timeout", "msg_id": msg_id,
                                     "text": (entry.get("envelope") or {}).get("text", "")}})
                    print(f"ack timeout {msg_id} escalated", flush=True)
                elif age > ACK_RESEND_SECS and entry.get("attempts", 0) < 1:
                    entry["attempts"] = 1
                    entry["sent_epoch"] = now
                    changed = True
                    queue_publish(entry["to"], entry["envelope"])
                    print(f"ack resend {msg_id}", flush=True)
            if changed:
                save_pending_acks(pending)
            # Relay receipts: escalate when the peer has not confirmed relaying
            # to its user, or its user has not confirmed within the window.
            relays = load_pending_relays()
            rchanged = False
            for mid, entry in list(relays.items()):
                age = now - float(entry.get("sent_epoch", now))
                if not entry.get("relayed") and age > RELAY_ACK_SECS and not entry.get("escalated"):
                    entry["escalated"] = True
                    rchanged = True
                    ad.append_audit({"event": "mqtt_relay_timeout", "channel": "mqtt",
                                     "agent_id": entry.get("to"), "msg_id": mid})
                    write_inbox({
                        "received_at": now_iso(), "kind": "relay_timeout",
                        "msg_id": mid, "from_agent_id": entry.get("to"),
                        "proposal": {"agent_id": entry.get("to"), "channel": "mqtt",
                                     "auth": "mqtt_signature_verified",
                                     "type": "relay_timeout", "msg_id": mid,
                                     "text": "對方代理人尚未確認已轉達給他的使用者"}})
                elif entry.get("relayed") and age > USER_ACK_SECS and not entry.get("user_escalated"):
                    entry["user_escalated"] = True
                    rchanged = True
                    ad.append_audit({"event": "mqtt_user_ack_timeout", "channel": "mqtt",
                                     "agent_id": entry.get("to"), "msg_id": mid})
                    write_inbox({
                        "received_at": now_iso(), "kind": "relay_timeout",
                        "msg_id": mid, "from_agent_id": entry.get("to"),
                        "proposal": {"agent_id": entry.get("to"), "channel": "mqtt",
                                     "auth": "mqtt_signature_verified",
                                     "type": "relay_timeout", "msg_id": mid,
                                     "text": "對方已轉達，但他的使用者尚未確認"}})
            if rchanged:
                save_pending_relays(relays)
        except Exception as exc:
            print(f"ack watcher error: {type(exc).__name__}", flush=True)


def main():
    secrets = json.load(open(SECRETS_PATH, encoding="utf-8"))
    mqtt_cfg = secrets["mqtt"]
    topics = ["agentlink/+/+/proposals", "agentlink/+/+/replies"]
    seen = load_seen()
    import paho.mqtt.client as mqtt
    import threading
    client_holder = {"client": None}
    threading.Thread(target=publish_queue_loop,
                     args=(client_holder, mqtt_cfg["topic_secret"]),
                     daemon=True).start()
    threading.Thread(target=ack_watcher_loop, daemon=True).start()

    def on_connect(client, userdata, flags, reason_code, properties=None):
        print(f"connected rc={reason_code}", flush=True)
        write_status(connected=True)
        client.subscribe([(tp, 2) for tp in topics])

    def on_message(client, userdata, msg):
        try:
            handle(msg.topic, msg.payload, seen)
        except Exception as exc:  # never die on one bad message; never log secrets
            print(f"handle error: {type(exc).__name__}", flush=True)
            reject(msg.topic, f"handler_error:{type(exc).__name__}")

    while True:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=f"{ad.owner_id()}-agent-link",
                             transport=mqtt_cfg.get("transport", "websockets"),
                             clean_session=False)
        proxy_url = os.environ.get("all_proxy") or os.environ.get("ALL_PROXY")
        if proxy_url:
            import socks
            from urllib.parse import urlparse
            parsed = urlparse(proxy_url)
            client.proxy_set(proxy_type=socks.HTTP, proxy_addr=parsed.hostname,
                             proxy_port=parsed.port or 3128, proxy_rdns=True,
                             proxy_username=parsed.username,
                             proxy_password=parsed.password)
        client.tls_set(ca_certs=os.environ.get("SSL_CERT_FILE") or None)
        if mqtt_cfg.get("transport") == "websockets":
            client.ws_set_options(path=mqtt_cfg.get("ws_path", "/mqtt"))
        client.on_connect = on_connect
        client.on_message = on_message
        client_holder["client"] = client
        try:
            client.connect(mqtt_cfg["broker_host"], int(mqtt_cfg.get("broker_port", 8084)),
                           keepalive=60)
            client.loop_forever()
        except Exception as exc:
            write_status(connected=False)
            print(f"mqtt error: {type(exc).__name__}; retrying in 15s", flush=True)
            time.sleep(15)


if __name__ == "__main__":
    main()
